from collections.abc import Callable
from copy import deepcopy
import os
import time
from threading import Event, Lock, Thread, Timer
from types import FunctionType, BuiltinFunctionType, MethodType
from typing import Any

from .utilities import to_datetime

CALLABLE = (FunctionType, BuiltinFunctionType, MethodType)


def _f(*args, **kwargs):
    return


class LiveParser():
    """
    OSCR's realtime parser
    """

    def __init__(
            self, start_callback: Callable[[], Any] | None = None,
            update_callback: Callable[[dict[tuple, dict], float], Any] | None = None,
            settings: dict[str] | None = None):
        """
        Creates LiveParser Instance.

        Parameters:
        - :param log_path: path to combatlog that is being analyzed
        - :param start_callback: function that is called immediately before the live parser starts
        to analyze the logfile initiated by the LiveParser.start() function; no arguments will be
        passed
        - :param update_callback: function that is called once every second when the parser is
        running; it will be passed a dictionary with the player data acquired in the last second as
        positional argument and the total combat time as second positional argument
        - :param settings: contains settings
            - "seconds_between_combats": number of inactive seconds after which a new engagement
            resets the collected data
        """
        self._active: Event = Event()
        self._lock: Lock = Lock()
        self._players: dict[str, dict[str]] = dict()
        self._inactive_seconds: float = 0.0
        self._reset: bool = False
        if isinstance(start_callback, CALLABLE):
            self.start_callback = start_callback
        else:
            self.start_callback = _f
        if isinstance(update_callback, CALLABLE):
            self.update_callback = update_callback
        else:
            self.update_callback = _f
        self._update_timer: Timer = Timer(interval=1, function=self.update_data)
        self._log_path: str | None = None
        self.settings = {
            'seconds_between_combats': 100
        }
        for key in self.settings:
            if key in settings:
                self.settings[key] = settings[key]

    def __del__(self):
        """
        Stops all active threads when the object is garbage-collected.
        """
        self.stop()

    @property
    def log_path(self):
        """Path to logfile the LiveParser will analyze"""
        return self._log_path

    def set_log_path(self, new_path: str) -> bool:
        """
        Sets new log path for LiveParser. Must be called before starting the LiveParser for the
        first time. Returns `True` if path was accepted, `False` otherwise.

        Parameters:
        - :param new_path: path to existing logfile
        """
        if os.path.isfile(new_path):
            self._log_path = new_path
            return True
        return False

    def start(self):
        """
        Initiates the parsing process.
        """
        if not self._active.is_set():
            self.start_callback()
            analyzer_thread = Thread(target=self.analyze, args=())
            analyzer_thread.start()
            self._update_timer = Timer(interval=1, function=self.update_data)
            self._update_timer.start()

    def stop(self):
        """
        Terminates the parsing process. Already running threads might perform one more data
        iteration before the process ends.
        """
        self._active.clear()
        self._update_timer.cancel()

    def update_data(self):
        """
        Refines the data and executes the update_callback. Runs once per second when active.
        """
        if not self._active:
            return
        self._update_timer = Timer(interval=1, function=self.update_data)
        self._update_timer.start()
        if len(self._players) < 1:
            return
        total_attacks_in = 0
        with self._lock:
            player_copy = deepcopy(self._players)
            for player in self._players.values():
                total_attacks_in += player['attacks_in_buffer']
                player['attacks_in_buffer'] = 0
                player['base_damage_buffer'] = 0
                player['damage_buffer'] = 0
        output = dict()
        first_player_attacks = list()
        last_player_attacks = list()
        for player, player_data in player_copy.items():
            _, handle_part = player.split(' ', maxsplit=1)
            index = handle_part.index('@')
            name_and_handle = (handle_part[:index], handle_part[index:-1])
            if player_data['combat_start'] is not None:
                first_player_attacks.append(player_data['combat_start'])
                last_player_attacks.append(player_data['combat_end'])
                combat_time = player_data['combat_end'] - player_data['combat_start']
                try:
                    dps = player_data['damage'] / combat_time
                except ZeroDivisionError:
                    dps = 0
                try:
                    hps = player_data['heal'] / combat_time
                except ZeroDivisionError:
                    hps = 0
            else:
                dps = 0
                hps = 0
                combat_time = 0
            try:
                debuff = (player_data['damage_buffer'] / player_data['base_damage_buffer']) - 1
            except ZeroDivisionError:
                debuff = 0
            try:
                attacks_in_share = player_data['attacks_in_buffer'] / total_attacks_in
            except ZeroDivisionError:
                attacks_in_share = 0
            output[name_and_handle] = {
                'dps': dps,
                'combat_time': combat_time,
                'local_debuff': debuff * 100,
                'local_attacks_in_share': attacks_in_share * 100,
                'hps': hps,
                'kills': player_data['kills'],
                'deaths': player_data['deaths']
            }
        if len(first_player_attacks) > 0:
            player_combat_duration = max(last_player_attacks) - min(first_player_attacks)
        else:
            player_combat_duration = 0
        self.update_callback(output, player_combat_duration)

    def analyze(self):
        """
        Analyzes the log continuously until LiveParser.stop() is called. Clears existing data first
        when called.
        """
        with self._lock:
            self._players = dict()
        self._reset = False
        with open(self.log_path, 'r', encoding='utf-8') as logfile:
            logfile.seek(0, 2)
            self._active.set()
            while self._active.is_set():
                line: str = logfile.readline()
                if not line:
                    time.sleep(0.5)
                    if self._reset:
                        continue
                    elif self._inactive_seconds >= self.settings['seconds_between_combats']:
                        self._inactive_seconds = 0
                        self._reset = True
                    else:
                        self._inactive_seconds += 0.5
                    continue
                if self._reset:
                    with self._lock:
                        self._players = dict()
                    self._reset = False
                self._inactive_seconds = 0
                line_data = line.split(',')
                if len(line_data) != 12:
                    continue
                timestamp = to_datetime(line_data[0].split('::')[0]).timestamp()
                player_attacks = line_data[1].startswith("P")
                player_attacked = line_data[5].startswith("P") and not line_data[2]
                if not player_attacks and not player_attacked:
                    continue
                magnitude = float(line_data[10])
                magnitude2 = float(line_data[11])
                is_shield = line_data[8] == 'Shield'
                is_heal = (
                    (is_shield and magnitude < 0 and magnitude2 >= 0)
                    or (line_data[8] == 'HitPoints' and magnitude < 0))
                is_kill = 'Kill' in line_data[9]
                magnitude = abs(magnitude)
                magnitude2 = abs(magnitude2)

                attacker_id = line_data[1]
                target_id = line_data[5]

                if player_attacks:
                    if attacker_id not in self._players:
                        with self._lock:
                            self._players[attacker_id] = {
                                'damage': 0,
                                'combat_start': None,
                                'combat_end': None,
                                'base_damage_buffer': 0,
                                'damage_buffer': 0,
                                'heal': 0,
                                'attacks_in_buffer': 0,
                                'kills': 0,
                                'deaths': 0
                            }
                            if (not is_heal and line_data[5] != '*'
                                    and attacker_id != target_id):
                                self._players[attacker_id]['combat_start'] = timestamp
                    if line_data[3] == '*' and line_data[5] == '*':
                        pass
                    elif is_heal:
                        with self._lock:
                            self._players[attacker_id]['heal'] += magnitude
                    else:
                        with self._lock:
                            self._players[attacker_id]['damage'] += magnitude
                            self._players[attacker_id]['damage_buffer'] += magnitude
                            self._players[attacker_id]['base_damage_buffer'] += magnitude2
                            if is_kill:
                                self._players[attacker_id]['kills'] += 1
                        # Self-damage does not affect combat time, same as in the offline
                        # parser (see parser.py). Own pets exploding on their owner after
                        # the fight is over would otherwise stretch the owner's combat
                        # time and deflate their DPS.
                        if attacker_id != target_id:
                            if self._players[attacker_id]['combat_start'] is None:
                                with self._lock:
                                    self._players[attacker_id]['combat_start'] = timestamp
                            with self._lock:
                                self._players[attacker_id]['combat_end'] = timestamp
                if player_attacked and not is_shield:
                    if target_id not in self._players:
                        with self._lock:
                            self._players[target_id] = {
                                'damage': 0,
                                'combat_start': None,
                                'base_damage_buffer': 0,
                                'damage_buffer': 0,
                                'heal': 0,
                                'attacks_in_buffer': 0,
                                'kills': 0,
                                'deaths': 0
                            }
                    with self._lock:
                        self._players[target_id]['attacks_in_buffer'] += 1
                        if is_kill:
                            self._players[target_id]['deaths'] += 1
