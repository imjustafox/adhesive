#!/usr/bin/env python3

"""Dump what Telegram actually says is inside a sticker pack.

Usage: python -m adhesive.inspect_pack https://t.me/addstickers/some_pack [...]

Handy when someone reports that a pack won't convert: it shows the mime types, file
sizes and sticker count that decide whether the pack can become a Signal pack at all.
"""

import sys

import anyio
import telethon.errors
from telethon import TelegramClient, tl

from .bot import load_config
from .glue import (
	SIGNAL_MAX_STICKERS,
	SIGNAL_MAX_STICKER_BYTES,
	classify_pack,
	get_sticker_set,
	parse_link,
	convert_to_signal,
)

def human(n):
	return f'{n / 1024:.1f} KiB'

async def inspect_pack(tg_client, link):
	try:
		converter, pack_info = parse_link(link)
	except ValueError:
		print(f'{link}: not a sticker pack link I understand')
		return

	if converter is not convert_to_signal:
		print(f'{link}: that\'s a Signal pack, this tool only inspects Telegram packs')
		return

	try:
		pack = await get_sticker_set(tg_client, tl.types.InputStickerSetShortName(short_name=pack_info[0]))
	except telethon.errors.StickersetInvalidError:
		print(f'{link}: sticker pack not found')
		return

	documents = list(pack.documents)
	kind, mime_types = classify_pack(documents)

	print(f'=== {pack.set.title} ({pack.set.short_name}) ===')
	print(f'kind:            {kind}')
	print(f'mime types:      {", ".join(sorted(m or "?" for m in mime_types))}')
	print(f'set.count:       {pack.set.count}')
	print(f'documents:       {len(documents)}')
	for flag in 'animated', 'videos', 'emojis', 'masks':
		value = getattr(pack.set, flag, None)
		if value is not None:
			print(f'set.{flag}:{" " * (12 - len(flag))}{value}')

	sizes = [document.size for document in documents]
	oversized = [size for size in sizes if size > SIGNAL_MAX_STICKER_BYTES]
	print(f'total size:      {human(sum(sizes))}')
	print(f'largest sticker: {human(max(sizes))}' if sizes else 'largest sticker: n/a')
	print(f'over Signal\'s {human(SIGNAL_MAX_STICKER_BYTES)} limit: {len(oversized)} sticker(s)')

	print()
	print('Verdict:')
	if kind != 'static':
		print(f'  ✗ {kind} packs cannot be converted to Signal')
	if len(documents) > SIGNAL_MAX_STICKERS:
		print(f'  ✗ {len(documents)} stickers is over Signal\'s limit of {SIGNAL_MAX_STICKERS}')
	if oversized:
		print(f'  • {len(oversized)} sticker(s) will be re-encoded to fit under {human(SIGNAL_MAX_STICKER_BYTES)}')
	if kind == 'static' and len(documents) <= SIGNAL_MAX_STICKERS:
		print('  ✓ convertible')
	print()

async def main():
	links = sys.argv[1:]
	if not links:
		print(__doc__.strip(), file=sys.stderr)
		raise SystemExit(2)

	config = load_config()
	tg_config = config['telegram']
	client = TelegramClient(
		tg_config.get('session_name', 'adhesive'), tg_config['api_id'], tg_config['api_hash'],
	)
	await client.start(bot_token=tg_config['api_token'])
	async with client:
		for link in links:
			await inspect_pack(client, link)

if __name__ == '__main__':
	anyio.run(main)
