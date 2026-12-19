from channels.db import database_sync_to_async, aclose_old_connections
from channels.exceptions import DenyConnection
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.db import connection, transaction
from django.urls import reverse
from django.contrib.sites.models import Site
from django.core.mail import send_mail
from django.db.models.functions import Now
from django.utils.timezone import make_aware
from autobahn.exception import Disconnected

from users.models import User, get_deleted_user
from .models import Match, MatchPlayer, NationsChat

from . import nations

import asyncio
import concurrent.futures
import json
import datetime
import logging

logger = logging.getLogger(__name__)

class TerminatePlay(Exception):
    pass

background_tasks = set()

def background_task_done(task):
    background_tasks.discard(task)
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:
        logger.error('Background task failed: %s', task.get_name(), exc_info=exception)

def start_background_task(coroutine, name):
    task = asyncio.create_task(coroutine, name=name)
    background_tasks.add(task)
    task.add_done_callback(background_task_done)

email_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix='email')

def send_email(address, subject, body):
    send_mail(subject, body, None, [address])

class ClientError(Exception):
    pass

def repr_with_limit(message, limit=512):
    text = repr(message)
    if len(text) > limit:
        return text[:limit] + '...'
    return text

def check_for_int(value, description):
    if not isinstance(value, int) or isinstance(value, bool):
        raise ClientError(f'{description} must be an integer, not {value!r}.')
    return value

def check_for_str(value, description, max_length=None):
    if not isinstance(value, str):
        raise ClientError(f'{description} must be a string, not {value!r}.')
    if max_length is not None and len(value) > max_length:
        raise ClientError(f'{description} is longer than {max_length} characters.')
    return value

class ErrorReportingConsumer(AsyncJsonWebsocketConsumer):
    def get_username(self):
        user = self.scope['user']
        if user.is_authenticated:
            return user.username
        return 'an anonymous user'

    async def dispatch(self, message):
        try:
            await super().dispatch(message)
        except ClientError as error:
            logger.warning(f'Ignored a message from {self.get_username()}: {error} Message: {repr_with_limit(message)}')
        except Exception as error:
            error.add_note(f'While handling {repr_with_limit(message)} from {self.get_username()}.')
            raise

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        if not text_data:
            raise ClientError('Expected a text frame with JSON in it.')
        await super().receive(text_data=text_data, bytes_data=bytes_data, **kwargs)

    @classmethod
    async def decode_json(cls, text_data):
        try:
            return json.loads(text_data)
        except json.JSONDecodeError as error:
            raise ClientError(f'The message is not valid JSON: {error}.') from None

class NationsConsumer(ErrorReportingConsumer):
    async def connect(self):
        user = self.scope['user']
        self.user_group_name = None
        if user.is_authenticated:
            user_id = user.pk
            self.user_group_name = f'nations_notifications_{user_id}'
            await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if self.user_group_name is not None:
            await self.channel_layer.group_discard(self.user_group_name, self.channel_name)

    @database_sync_to_async
    def get_number_of_turns_from_db(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return 0
        archive_threshold = make_aware(datetime.datetime.now() - datetime.timedelta(days=7))
        return len(Match.objects.filter(current_player=user, new_turn__gte=archive_threshold)) + len(MatchPlayer.objects.filter(player=user, accepted=False, match__new_turn__gte=archive_threshold))

    async def new_turn(self, event):
        await self.send_turns_info()

    async def notes_update(self, event):
        pass

    async def send_turns_info(self):
        number_of_turns = await self.get_number_of_turns_from_db()
        try:
            await self.send_json({'turns': number_of_turns})
        except Disconnected:
            pass

    async def receive_json(self, content):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        await aclose_old_connections()
        await self.send_turns_info()

class MatchInfo:
    def __init__(self, match_id):
        self.match_id = match_id
        self.match = None
        self.players = None
        self.match_players = None
        self.player_count = None
        self.growth_resources = None
        self.fixed_initial_player_order = None
        self.extra_draft_nations = None
        self.resource_remainder_tiebreaker = None
        self.card_draw_limits = None
        self.weighted_card_draw = None
        self.korea_nerf = None
        self.lincoln_nerf = None
        self.player_growth_resources = None
        self.replay_lines = []
        self.move_number = None
        self.prev_player = None
        self.current_player = None
        self.game_over = False
        self.log = None
        self.state = None

    def rules(self):
        rules = {'growth_resources': self.growth_resources}
        if self.growth_resources < 0:
            rules['player_growth_resources'] = self.player_growth_resources
        for rule in ('fixed_initial_player_order', 'resource_remainder_tiebreaker', 'card_draw_limits', 'weighted_card_draw', 'korea_nerf', 'lincoln_nerf'):
            if getattr(self, rule):
                rules[rule] = True
        if self.extra_draft_nations != 0:
            rules['extra_draft_nations'] = self.extra_draft_nations
        return rules

class NationsMatchConsumer(ErrorReportingConsumer):
    REPLAY_COMMANDS = ('round', 'back', 'stay', 'forward', 'to', 'end')

    async def connect(self):
        match_id = self.scope['url_route']['kwargs']['match_id']
        self.match_info = MatchInfo(match_id)
        self.replay_info = MatchInfo(match_id)
        if not await self.match_exists_in_db():
            raise DenyConnection()
        await self.get_match_info()
        self.sent_initial_info = False
        self.avoid_duplicate_updates = False
        self.avoid_notes_update_feedback = False
        self.match_group_name = f'nations_match_{self.match_info.match_id}'
        await self.channel_layer.group_add(self.match_group_name, self.channel_name)
        user = self.scope['user']
        self.user_group_name = None
        if user.is_authenticated:
            user_id = user.pk
            self.user_group_name = f'nations_notifications_{user_id}'
            await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.match_group_name, self.channel_name)
        if self.user_group_name is not None:
            await self.channel_layer.group_discard(self.user_group_name, self.channel_name)

    @database_sync_to_async
    def get_user_from_db(self, username):
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            user = get_deleted_user()
        return user

    @database_sync_to_async
    def match_exists_in_db(self):
        return Match.objects.filter(match_id=self.match_info.match_id).exists()

    @database_sync_to_async
    def get_match_and_players_from_db(self):
        match = Match.objects.select_related('current_player').get(match_id=self.match_info.match_id)
        match_players = match.players.select_related('player').order_by('pk')
        players = [match_player.player for match_player in match_players][:match.player_count]
        return (match, players, match_players, match.current_player.username)

    async def get_match(self):
        (match, players, match_players, current_player) = await self.get_match_and_players_from_db()
        self.match_info.match = match
        self.match_info.players = players
        self.match_info.match_players = {match_player.player.username: match_player for match_player in match_players}
        self.match_info.player_count = match.player_count
        self.match_info.growth_resources = match.growth_resources
        self.match_info.fixed_initial_player_order = match.fixed_initial_player_order
        self.match_info.extra_draft_nations = match.extra_draft_nations
        self.match_info.resource_remainder_tiebreaker = match.resource_remainder_tiebreaker
        self.match_info.card_draw_limits = match.card_draw_limits
        self.match_info.weighted_card_draw = match.weighted_card_draw
        self.match_info.korea_nerf = match.korea_nerf
        self.match_info.lincoln_nerf = match.lincoln_nerf
        self.match_info.replay_lines = match.replay.strip().splitlines()
        self.match_info.current_player = current_player
        self.match_info.game_over = match.game_over
        self.match_info.player_growth_resources = {player.username: await self.get_growth_resources(player) for player in players}

    def save_match_to_db(self):
        match = self.match_info.match
        match.replay = '\n'.join(self.match_info.replay_lines).strip() + '\n'
        if self.match_info.game_over:
            user = get_deleted_user()
        else:
            try:
                user = User.objects.get(username=self.match_info.current_player)
            except User.DoesNotExist:
                user = get_deleted_user()
        match.current_player = user
        if self.match_info.state is not None:
            match.current_player_order = ' '.join(self.match_info.state['player_order'])
            match.current_round = self.match_info.state['round']
        match.game_over = self.match_info.game_over
        update_fields = ['replay', 'current_player', 'current_player_order', 'current_round', 'game_over']
        if self.match_info.prev_player != self.match_info.current_player:
            match.new_turn = Now()
            update_fields.append('new_turn')
        match.save(update_fields=update_fields)

    def save_player_info_to_db(self, user):
        match_player = self.match_info.match_players[user.username]
        player_state = self.match_info.state['players'][user.username]
        nation = player_state['nation']
        if nation:
            match_player.nation = nation
            match_player.score = player_state['score']
            match_player.resource_remainder = player_state['resource_remainder']
        else:
            match_player.nation = ''
            match_player.score = 0
            match_player.resource_remainder = 0
        match_player.save(update_fields=['nation', 'score', 'resource_remainder'])

    @database_sync_to_async
    @transaction.atomic
    def save_match(self, creating=False):
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute('SET LOCAL synchronous_commit = off')
        if creating:
            replay = '\n'.join(self.match_info.replay_lines).strip() + '\n'
            if not Match.objects.filter(match_id=self.match_info.match_id, replay='').update(replay=replay):
                return False
        self.save_match_to_db()
        if self.match_info.state is not None:
            for player in self.match_info.players:
                self.save_player_info_to_db(player)
        return True

    async def get_growth_resources(self, user):
        return self.match_info.match_players[user.username].growth_resources

    @database_sync_to_async
    def get_accepted_players_from_db(self):
        return [player.player.username for player in self.match_info.match.players.filter(accepted=True).select_related('player')]

    async def has_accepted(self):
        if not self.scope['user'].is_authenticated:
            return False
        return self.scope['user'].username in (await self.get_accepted_players_from_db())

    @database_sync_to_async
    def add_player_to_match_db(self, match, player, growth_resources):
        try:
            match_player = self.match_info.match_players[player.username]
        except KeyError:
            match_player = None
        if match_player is not None:
            match_player.growth_resources = growth_resources
            match_player.accepted = True
            match_player.save(update_fields=['growth_resources', 'accepted'])
        else:
            MatchPlayer.objects.create(match=match, player=player, growth_resources=growth_resources, accepted=True)
        match.new_turn = Now()
        match.save(update_fields=['new_turn'])

    @database_sync_to_async
    def remove_player_from_match_db(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        try:
            match_player = self.match_info.match.players.get(player=user)
        except MatchPlayer.DoesNotExist:
            return
        match_player.delete()
        self.match_info.match.new_turn = Now()
        self.match_info.match.save(update_fields=['new_turn'])

    @database_sync_to_async
    def update_last_chat_in_db(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        try:
            match_player = self.match_info.match_players[user.username]
        except KeyError:
            return
        try:
            last_chat = self.match_info.match.chats.latest('pk')
        except NationsChat.DoesNotExist:
            return
        match_player.last_chat = last_chat.pk
        match_player.save(update_fields=['last_chat'])

    @database_sync_to_async
    def get_chat_log_from_db(self):
        chats = self.match_info.match.chats.select_related('player').order_by('pk')
        chat_log = []
        for chat in chats:
            chat_log.append({'timestamp': chat.created.isoformat(), 'player': chat.player.username, 'message': chat.message})
        return chat_log

    @database_sync_to_async
    def save_chat_to_db(self, player, message):
        chat = NationsChat.objects.create(match=self.match_info.match, player=player, message=message)
        try:
            match_player = self.match_info.match_players[player.username]
        except KeyError:
            match_player = None
        if match_player is not None:
            match_player.last_chat = chat.pk
            match_player.save(update_fields=['last_chat'])
        return chat

    @database_sync_to_async
    def get_notes_from_db(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return ''
        try:
            match_player = self.match_info.match.players.get(player=user)
        except MatchPlayer.DoesNotExist:
            return ''
        return match_player.notes

    @database_sync_to_async
    def save_notes_to_db(self, notes):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        try:
            match_player = self.match_info.match_players[user.username]
        except KeyError:
            return
        match_player.notes = notes[:4000]
        match_player.save(update_fields=['notes'])

    @database_sync_to_async
    def get_number_of_turns_from_db(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return 0
        archive_threshold = make_aware(datetime.datetime.now() - datetime.timedelta(days=7))
        return len(Match.objects.filter(current_player=user, new_turn__gte=archive_threshold)) + len(MatchPlayer.objects.filter(player=user, accepted=False, match__new_turn__gte=archive_threshold))

    async def make_move(self, move):
        next_move = move
        if self.match_info.state is not None:
            undo_allowed = self.match_info.state['undo_allowed']
            if move is not None and move == 'UNDO':
                if undo_allowed:
                    self.match_info.replay_lines.pop()
                    next_move = None

        def move_getter(choice, options, undo_allowed):
            nonlocal next_move
            if next_move is None:
                raise TerminatePlay()
            option_strings = [str(option) for option in options]
            if next_move in option_strings:
                option = options[option_strings.index(next_move)]
            else:
                option = next_move
            next_move = None
            return option

        replay = '\n'.join(self.match_info.replay_lines).strip() + '\n'
        nations_match = nations.Match(move_getter=move_getter, replay=replay)
        try:
            nations_match.play()
        except TerminatePlay:
            pass
        self.match_info.log = nations_match.get_log()
        self.match_info.state = nations_match.get_state()
        if move is not None and move != 'UNDO' and not self.match_info.state['invalid_move']:
            if '' not in self.match_info.replay_lines:
                self.match_info.replay_lines.append('')
            self.match_info.replay_lines.append(move)
        self.match_info.move_number = self.match_info.state['move_number']
        if self.replay_info.move_number is not None:
            if self.replay_info.move_number > self.match_info.move_number:
                self.replay_info.move_number = self.match_info.move_number
                (self.replay_info.log, self.replay_info.state) = await self.get_replay_log_state()
        self.match_info.prev_player = self.match_info.current_player
        self.match_info.current_player = self.match_info.state['next_move_player']
        self.match_info.game_over = self.match_info.state['game_over']

    async def get_replay_log_state(self):
        def move_getter(choice, options, undo_allowed):
            raise TerminatePlay()

        if '' not in self.match_info.replay_lines:
            index = len(self.match_info.replay_lines)
        else:
            index = self.match_info.replay_lines.index('') + 1 + self.replay_info.move_number
        replay = '\n'.join(self.match_info.replay_lines[:index]).strip() + '\n'
        nations_match = nations.Match(move_getter=move_getter, replay=replay)
        try:
            nations_match.play()
        except TerminatePlay:
            pass
        log = nations_match.get_log()
        state = nations_match.get_state()
        return (log, state)

    async def get_match_info(self):
        if self.match_info.replay_lines and self.match_info.state:
            return
        await self.get_match()
        if not self.match_info.replay_lines and len(await self.get_accepted_players_from_db()) == self.match_info.player_count:
            await self.create_match()
            await self.get_match()
        replay_lines = self.match_info.replay_lines
        state = self.match_info.state
        if replay_lines and not state:
            await self.make_move(None)
            self.match_info.move_number = self.match_info.state['move_number']
            self.match_info.current_player = self.match_info.state['next_move_player']
            self.match_info.game_over = self.match_info.state['game_over']

    async def create_match(self):
        def move_getter(choice, options, undo_allowed):
            raise TerminatePlay()

        rules = self.match_info.rules()
        player_names = [player.username for player in self.match_info.players]
        nations_match = nations.Match(player_names=player_names, move_getter=move_getter, rules=rules)
        try:
            nations_match.play()
        except TerminatePlay:
            pass
        self.match_info.replay_lines = nations_match.get_replay().strip().splitlines()
        self.match_info.log = nations_match.get_log()
        self.match_info.state = nations_match.get_state()
        self.match_info.move_number = self.match_info.state['move_number']
        self.match_info.current_player = self.match_info.state['next_move_player']
        self.match_info.game_over = self.match_info.state['game_over']
        if not await self.save_match(creating=True):
            self.match_info.log = None
            self.match_info.state = None
            return
        await self.notify()

    async def received_info_request(self):
        if not self.sent_initial_info:
            await self.send_chat_log()
            await self.send_notes()
            await self.send_match_info()
        await self.send_turns_info()

    async def received_join(self, join_info):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        is_superuser = user.is_superuser
        players = self.match_info.players
        player_count = self.match_info.player_count
        if is_superuser or (user in players and await self.has_accepted()) or (user not in players and len(players) == player_count):
            return
        if self.match_info.growth_resources > 0:
            growth_resources = self.match_info.growth_resources
        else:
            growth_resources = check_for_int(join_info, 'Growth resources')
            if growth_resources not in (1, 2, 3, 4):
                raise ClientError(f'Growth resources must be from 1 to 4, not {growth_resources}.')
        await self.add_player_to_match_db(self.match_info.match, user, growth_resources)
        await self.get_match_info()
        await self.send_match_info()
        self.avoid_duplicate_updates = True
        group_message = {'type': 'state_change_message', 'move': None}
        await self.channel_layer.group_send(self.match_group_name, group_message)
        await self.channel_layer.group_send(f'nations_notifications_{user.pk}', {'type': 'new_turn'})

    async def received_decline(self):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        await self.remove_player_from_match_db()
        await self.get_match_info()
        await self.send_match_info()
        self.avoid_duplicate_updates = True
        group_message = {'type': 'state_change_message', 'move': None}
        await self.channel_layer.group_send(self.match_group_name, group_message)
        await self.channel_layer.group_send(f'nations_notifications_{user.pk}', {'type': 'new_turn'})

    async def received_move(self, move):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        username = user.username
        is_superuser = user.is_superuser
        if not self.match_info.game_over and (username == self.match_info.current_player or is_superuser):
            await self.make_move(move)
            await self.save_match()
            await self.send_match_info()
            self.avoid_duplicate_updates = True
            group_message = {'type': 'state_change_message', 'move': move}
            await self.channel_layer.group_send(self.match_group_name, group_message)
            if self.match_info.prev_player != self.match_info.current_player:
                await self.notify()

    async def received_chat(self, chat):
        user = self.scope['user']
        if not user.is_authenticated:
            return
        check_for_str(chat, 'A chat message', max_length=255)
        chat_object = await self.save_chat_to_db(user, chat)
        group_message = {'type': 'chat_message', 'timestamp': chat_object.created.isoformat(), 'player': user.username, 'chat': chat}
        await self.channel_layer.group_send(self.match_group_name, group_message)

    async def received_notes(self, notes):
        check_for_str(notes, 'Notes')
        await self.save_notes_to_db(notes)
        message = {
            'ack_notes': None
        }
        try:
            await self.send_json(message)
        except Disconnected:
            return
        user = self.scope['user']
        self.avoid_notes_update_feedback = True
        await self.channel_layer.group_send(f'nations_notifications_{user.pk}', {'type': 'notes_update'})

    async def adjust_replay_position(self, position, command):
        for (command_type, command_value) in command.items():
            if command_type == 'round':
                if command_value in self.match_info.state['round_starts']:
                    return self.match_info.state['round_starts'][command_value]
                else:
                    return position
            elif command_type == 'back':
                if position > 0:
                    return position - 1
                else:
                    return 0
            elif command_type == 'stay':
                return position
            elif command_type == 'forward':
                if position < self.match_info.move_number:
                    return position + 1
                else:
                    return position
            elif command_type == 'to':
                if command_value <= 0:
                    return 0
                elif command_value > self.match_info.move_number:
                    return self.match_info.move_number
                else:
                    return command_value
            elif command_type == 'end':
                return None
        return position

    def check_replay_command(self, command):
        if not isinstance(command, dict) or len(command) != 1:
            raise ClientError(f'A replay command must be an object with one key, not {command!r}.')
        ((command_type, command_value),) = command.items()
        if command_type not in self.REPLAY_COMMANDS:
            raise ClientError(f'Unknown replay command {command_type!r}.')
        if command_type in ('round', 'to'):
            check_for_int(command_value, f'The value of replay command {command_type!r}')

    async def received_replay_command(self, command):
        self.check_replay_command(command)
        if self.replay_info.move_number is None:
            self.replay_info.move_number = self.match_info.move_number
        self.replay_info.move_number = await self.adjust_replay_position(self.replay_info.move_number, command)
        if self.replay_info.move_number is None:
            await self.send_match_info()
            return
        (self.replay_info.log, self.replay_info.state) = await self.get_replay_log_state()
        await self.send_replay_info()

    async def receive_json(self, content):
        if content is not None and not isinstance(content, dict):
            raise ClientError(f'A message must be an object or null, not {type(content).__name__}.')
        await aclose_old_connections()
        await self.get_match_info()
        if content is not None and 'replay' in content:
            await self.received_replay_command(content['replay'])
            return
        if not self.scope['user'].is_authenticated:
            await self.received_info_request()
            return
        if content is None:
            await self.received_info_request()
        elif 'join' in content:
            await self.received_join(content['join'])
        elif 'decline' in content:
            await self.received_decline()
        elif 'move' in content:
            await self.received_move(check_for_str(content['move'], 'A move'))
        elif 'chat' in content:
            await self.received_chat(content['chat'])
        elif 'notes' in content:
            await self.received_notes(content['notes'])
        else:
            raise ClientError(f'Unknown message with keys {sorted(content.keys())}.')

    async def state_change_message(self, event):
        if self.avoid_duplicate_updates:
            self.avoid_duplicate_updates = False
            return
        await self.get_match_info()
        if event['move'] is not None:
            await self.make_move(event['move'])
        await self.send_match_info()

    async def new_turn(self, event):
        await self.send_turns_info()

    async def notes_update(self, event):
        if self.avoid_notes_update_feedback:
            self.avoid_notes_update_feedback = False
            return
        await self.send_notes()

    async def send_match_info(self):
        if self.replay_info.move_number is not None:
            await self.send_replay_info()
            return
        await self.get_match_info()
        if self.match_info.players is None:
            return
        replay_lines = self.match_info.replay_lines
        players = self.match_info.players
        player_growth_resources = self.match_info.player_growth_resources
        if replay_lines and players and player_growth_resources and all(player.username in player_growth_resources for player in players):
            accepted_players = [player.username for player in players]
        else:
            accepted_players = await self.get_accepted_players_from_db()
        player_names = [player.username for player in self.match_info.players]
        message = {
            'replaying': False,
            'replay_position': self.match_info.move_number,
            'move_number': self.match_info.move_number,
            'players': player_names,
            'accepted': accepted_players,
            'growth_resources': player_growth_resources,
            'state': self.match_info.state,
            'log': self.match_info.log
        }
        try:
            await self.send_json(message)
        except Disconnected:
            return
        self.sent_initial_info = True

    async def send_replay_info(self):
        self.replay_info.state['round_starts'] = dict(self.match_info.state['round_starts'])
        player_names = [player.username for player in self.match_info.players]
        message = {
            'replaying': True,
            'replay_position': self.replay_info.move_number,
            'move_number': self.match_info.move_number,
            'players': player_names,
            'accepted': player_names,
            'growth_resources': self.match_info.player_growth_resources,
            'state': self.replay_info.state,
            'log': self.replay_info.log
        }
        try:
            await self.send_json(message)
        except Disconnected:
            pass

    async def send_turns_info(self):
        number_of_turns = await self.get_number_of_turns_from_db()
        try:
            await self.send_json({'turns': number_of_turns})
        except Disconnected:
            pass

    async def send_chat_log(self):
        chat_log = await self.get_chat_log_from_db()
        message = {
            'chat_log': chat_log
        }
        try:
            await self.send_json(message)
        except Disconnected:
            return
        await self.update_last_chat_in_db()

    async def chat_message(self, event):
        message = {
            'chat': {
                'timestamp': event['timestamp'],
                'player': event['player'],
                'message': event['chat']
            }
        }
        try:
            await self.send_json(message)
        except Disconnected:
            return
        await self.update_last_chat_in_db()

    async def send_notes(self):
        notes = await self.get_notes_from_db()
        message = {
            'notes': notes
        }
        try:
            await self.send_json(message)
        except Disconnected:
            pass

    async def notify(self):
        if self.match_info.prev_player is not None:
            prev_player_user = await self.get_user_from_db(self.match_info.prev_player)
            await self.channel_layer.group_send(f'nations_notifications_{prev_player_user.pk}', {'type': 'new_turn'})
        if self.match_info.current_player is not None:
            current_player_user = await self.get_user_from_db(self.match_info.current_player)
            await self.channel_layer.group_send(f'nations_notifications_{current_player_user.pk}', {'type': 'new_turn'})
            if current_player_user.turn_notification_emails:
                self.notify_by_email(current_player_user, False)
        if self.match_info.game_over:
            for player in self.match_info.players:
                user = await self.get_user_from_db(player.username)
                if user.turn_notification_emails:
                    self.notify_by_email(user, True)

    def notify_by_email(self, user, game_over):
        name = f'Nations match {self.match_info.match_id} email to {user.username} (game_over={game_over})'
        start_background_task(self.notify_by_email_in_background(user, game_over), name)

    async def notify_by_email_in_background(self, user, game_over):
        hostname = (await database_sync_to_async(Site.objects.get_current)()).domain
        match_url = reverse('Nations:match', kwargs={'pk': str(self.match_info.match_id)})
        if game_over:
            subject = f'[Tabony Games] Nations match {self.match_info.match_id} complete!'
            body = f"""\
{user.username},

See the results at https://{hostname}{match_url}
"""
        else:
            subject = f'[Tabony Games] Your turn in Nations match {self.match_info.match_id}!'
            body = f"""\
{user.username},

It's your turn in https://{hostname}{match_url}
"""
        await asyncio.get_running_loop().run_in_executor(email_executor, send_email, user.email, subject, body)
