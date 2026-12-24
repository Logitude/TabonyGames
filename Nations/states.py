from . import nations

import logging
import collections
import pickle

logger = logging.getLogger(__name__)

MAX_CACHE_BYTES = 64 * 1024 * 1024

class TerminatePlay(Exception):
    pass

class NationsStates:
    def __init__(self, header, moves):
        self.header = header
        self.moves = moves
        self.log = ''
        self.positions = {}

    def size(self):
        base_size = 1000
        log_size = len(self.log)
        replay_size = sum(len(line) + 60 for line in (self.header + self.moves))
        states_size = sum(len(state) + 200 for (state, log_length) in self.positions.values())
        return base_size + log_size + replay_size + states_size

    def get(self, header, moves):
        if self.header != header or self.moves[:len(moves)] != moves or len(moves) not in self.positions:
            return None
        (state, log_length) = self.positions[len(moves)]
        return (self.log[:log_length], pickle.loads(state))

    def add(self, moves, log, state):
        if self.moves[:len(moves)] != moves:
            common = 0
            for (old_move, new_move) in zip(self.moves, moves):
                if old_move != new_move:
                    break
                common += 1
            self.moves = moves
            self.positions = {move_number: position for (move_number, position) in self.positions.items() if move_number <= common}
            self.log = self.log[:max((log_length for (state, log_length) in self.positions.values()), default=0)]
        if log.startswith(self.log):
            self.log = log
        elif not self.log.startswith(log):
            self.positions = {}
            self.log = log
        self.positions[len(moves)] = (pickle.dumps(state), len(log))

class PositionCache:
    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.matches = collections.OrderedDict()
        self.sizes = {}
        self.total_bytes = 0
        self.misses = 0
        self.hits = 0

    def get(self, match_id, header, moves):
        if match_id not in self.matches:
            position = None
        else:
            self.matches.move_to_end(match_id)
            position = self.matches[match_id].get(header, moves)
        if position is None:
            self.misses += 1
        else:
            self.hits += 1
        accesses = self.misses + self.hits
        if accesses % 100 == 0:
            logger.warning(f'PositionCache accesses: {accesses}, hit rate: {self.hits / accesses * 100.0:.1f}%, entries: {len(self.matches)}, bytes: {self.total_bytes}')
        return position

    def add(self, match_id, header, moves, log, state):
        match = self.matches.get(match_id)
        if match is None or match.header != header:
            match = NationsStates(header, moves)
        match.add(moves, log, state)
        self.matches[match_id] = match
        self.matches.move_to_end(match_id)
        self.total_bytes -= self.sizes.get(match_id, 0)
        self.sizes[match_id] = match.size()
        self.total_bytes += self.sizes[match_id]
        while self.total_bytes > self.max_bytes:
            (oldest_match_id, match) = self.matches.popitem(last=False)
            self.total_bytes -= self.sizes.pop(oldest_match_id)

position_cache = PositionCache(MAX_CACHE_BYTES)

def split_replay(replay_lines):
    if '' not in replay_lines:
        return (replay_lines[:], [])
    index = replay_lines.index('')
    return (replay_lines[:index], replay_lines[index + 1:])

def make_moves(match_id, header, moves):
    remaining_moves = moves[-1:]
    move_offered = False

    def move_getter(choice, options, undo_allowed):
        nonlocal move_offered
        if not remaining_moves:
            raise TerminatePlay()
        move = remaining_moves.pop()
        move_offered = move in options
        return move

    replay = '\n'.join(header + [''] + moves[:-1]).strip() + '\n'
    match = nations.Match(move_getter=move_getter, replay=replay)
    try:
        match.play()
    except TerminatePlay:
        pass
    state = match.get_state()
    if move_offered and state['invalid_move'] is not None:
        logger.error(f'Nations implementation bug: match {match_id}: move {len(moves)}: {moves[-1]!r}\nInvalid move: {state["invalid_move"]}\nReplay before the move:\n{replay}')
    return (match.get_log(), state)

async def get_log_state(match_id, replay_lines, move_number=None):
    (header, moves) = split_replay(replay_lines)
    if move_number is not None:
        moves = moves[:move_number]
    position = position_cache.get(match_id, header, moves)
    if position is None:
        position = make_moves(match_id, header, moves)
        position_cache.add(match_id, header, moves, *position)
    return position
