import asyncio
import random
import time
from functools import lru_cache

import discord
from discord.ext import commands


EMPTY = '⬜'
X = '❌'
O = '⭕'
NUMBERS = ['1️⃣', '2️⃣', '3️⃣', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣', '9️⃣']
LINES = [(0, 1, 2), (3, 4, 5), (6, 7, 8),
         (0, 3, 6), (1, 4, 7), (2, 5, 8),
         (0, 4, 8), (2, 4, 6)]
MOVE_TIMEOUT = 60.0

game_started = False
bot = None


def init_tictactoe(bot_instance):
    global bot
    bot = bot_instance


def display_board(board):
    return "\n".join(" ".join(board[row:row + 3]) for row in range(0, 9, 3))


def check_winner(board, symbol):
    return any(board[a] == board[b] == board[c] == symbol for a, b, c in LINES)


def is_board_full(board):
    return EMPTY not in board


@lru_cache(maxsize=None)
def _minimax(board, player, ai, human):
    """Score `board` (a tuple) from the AI's point of view with `player` to move.

    Wins are worth more the sooner they happen, losses cost less the later
    they happen, so the AI takes the fastest win and delays a loss.
    """
    if check_winner(board, ai):
        return 10
    if check_winner(board, human):
        return -10
    if EMPTY not in board:
        return 0

    nxt = human if player == ai else ai
    scores = []
    for i, cell in enumerate(board):
        if cell == EMPTY:
            child = board[:i] + (player,) + board[i + 1:]
            score = _minimax(child, nxt, ai, human)
            # Shrink the magnitude by one per ply so earlier results count more.
            scores.append(score - 1 if score > 0 else score + 1 if score < 0 else 0)
    return max(scores) if player == ai else min(scores)


def get_ai_move(board, ai=O, human=X):
    """Return the index of an optimal move for `ai`, picking randomly among equally good moves."""
    state = tuple(board)
    best_score = None
    best_moves = []
    for i, cell in enumerate(state):
        if cell != EMPTY:
            continue
        child = state[:i] + (ai,) + state[i + 1:]
        score = _minimax(child, human, ai, human)
        if best_score is None or score > best_score:
            best_score, best_moves = score, [i]
        elif score == best_score:
            best_moves.append(i)
    return random.choice(best_moves)


async def _add_move_reactions(message, board):
    """Add 1-9 once, in order, skipping squares that are already taken.

    Runs in the background so players can move as soon as their number appears.
    """
    try:
        for i, emoji in enumerate(NUMBERS):
            if board[i] != EMPTY:
                continue
            await message.add_reaction(emoji)
            if board[i] != EMPTY:
                # The square was taken while this reaction was being added.
                await _clear_square(message, i)
    except discord.HTTPException as e:
        print(f'Could not add tic tac toe reactions: {e!r}')


async def _clear_square(message, index):
    """Remove a taken square's number so it can't be picked again."""
    emoji = NUMBERS[index]
    try:
        await message.clear_reaction(emoji)
    except discord.Forbidden:
        # Without Manage Messages the bot can only remove its own reaction.
        try:
            await message.remove_reaction(emoji, bot.user)
        except discord.HTTPException:
            pass
    except discord.HTTPException:
        pass


async def _remove_user_reaction(message, emoji, user):
    try:
        await message.remove_reaction(emoji, user)
    except discord.HTTPException:
        pass


async def _play(ctx, opponent):
    board = [EMPTY] * 9
    symbols = {ctx.author.id: X}
    if opponent:
        symbols[opponent.id] = O
    turn = random.choice([ctx.author, opponent]) if opponent else ctx.author

    message = await ctx.send(f"{turn.mention}'s turn\n{display_board(board)}")
    adder = asyncio.create_task(_add_move_reactions(message, board))

    try:
        while True:
            deadline = time.monotonic() + MOVE_TIMEOUT
            while True:
                def check(reaction, user):
                    return (reaction.message.id == message.id
                            and str(reaction.emoji) in NUMBERS
                            and user.id in symbols)

                remaining = deadline - time.monotonic()
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    reaction, user = await bot.wait_for('reaction_add', timeout=remaining, check=check)
                except asyncio.TimeoutError:
                    await message.edit(content=f"{turn.mention} took too long to make a move. The game has ended.\n"
                                               f"{display_board(board)}")
                    return

                emoji = str(reaction.emoji)
                move = NUMBERS.index(emoji)
                if user.id == turn.id and board[move] == EMPTY:
                    break
                # Out of turn, or a square that's already taken: undo the reaction and keep waiting.
                asyncio.create_task(_remove_user_reaction(message, emoji, user))

            symbol = symbols[turn.id]
            board[move] = symbol
            pending = [_clear_square(message, move)]

            if check_winner(board, symbol):
                await asyncio.gather(*pending, message.edit(content=f"{turn.mention} wins!\n{display_board(board)}"))
                return
            if is_board_full(board):
                await asyncio.gather(*pending, message.edit(content=f"It's a draw!\n{display_board(board)}"))
                return

            if opponent:
                turn = opponent if turn.id == ctx.author.id else ctx.author
            else:
                # Bot's turn: it answers immediately, so the player is up again.
                ai_move = get_ai_move(board, O, X)
                board[ai_move] = O
                pending.append(_clear_square(message, ai_move))
                if check_winner(board, O):
                    await asyncio.gather(*pending, message.edit(content=f"The bot wins!\n{display_board(board)}"))
                    return
                if is_board_full(board):
                    await asyncio.gather(*pending, message.edit(content=f"It's a draw!\n{display_board(board)}"))
                    return

            await asyncio.gather(*pending, message.edit(content=f"{turn.mention}'s turn\n{display_board(board)}"))
    finally:
        adder.cancel()
        try:
            await message.clear_reactions()
        except discord.HTTPException:
            pass


# Command to play against the bot or another user
@commands.command(name='toe')
async def tic_tac_toe(ctx, opponent: discord.User = None):
    global game_started
    print(f'Received tictactoe command: {ctx.message.content}')

    if game_started:
        await ctx.send("A game is already in progress.")
        return

    if opponent:
        if opponent.id == ctx.author.id:
            await ctx.send("You can't play against yourself!")
            return
        if opponent.bot:
            await ctx.send("To play against the bot, just type `!toe`.")
            return
        challenge = await ctx.send(f"{opponent.mention}, {ctx.author.mention} has challenged you to a game of Tic Tac Toe!\n"
                                   "React with ✅ to accept or ❌ to decline.")
        for emoji in ('✅', '❌'):
            await challenge.add_reaction(emoji)
        try:
            reaction, _ = await bot.wait_for(
                'reaction_add', timeout=60.0,
                check=lambda r, u: r.message.id == challenge.id and u.id == opponent.id and str(r.emoji) in ('✅', '❌'))
        except asyncio.TimeoutError:
            await ctx.send(f"{opponent.mention} did not respond. The challenge has been declined.")
            return
        if str(reaction.emoji) == '❌':
            await ctx.send(f"{opponent.mention} has declined the challenge.")
            return
    else:
        await ctx.send(f"{ctx.author.mention}, you are playing against the bot.")

    if game_started:
        await ctx.send("A game is already in progress.")
        return

    game_started = True
    try:
        await _play(ctx, opponent)
    except Exception as e:
        print(f'Tic tac toe error: {e!r}')
        await ctx.send(f"An unexpected error occurred: {e}")
    finally:
        # Always free the slot, including after a timeout, so !toe never stays blocked.
        game_started = False
