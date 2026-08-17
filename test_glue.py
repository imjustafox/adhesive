"""Tests for the Telegram -> Signal conversion path, with Telegram and Signal mocked out.

Covers the cases that used to make large packs fail. Run with `python test_glue.py`.
"""
import io, os, sys, random
import anyio
import PIL.Image
from telethon import tl
import telethon.errors

from adhesive import glue
from adhesive.glue import (
	SIGNAL_MAX_STICKER_BYTES, SIGNAL_MAX_STICKERS, convert_to_signal, convert_pack_interactive,
	parse_link, classify_pack, IN_PROGRESS,
)

random.seed(1234)

def make_webp(size=(512, 512), noisy=True, quality=100):
	"""Noisy images compress badly, which is how we get a >300 KiB sticker."""
	im = PIL.Image.new('RGBA', size)
	px = im.load()
	for y in range(size[1]):
		for x in range(size[0]):
			if noisy:
				px[x, y] = (random.randrange(256), random.randrange(256), random.randrange(256), 255)
			else:
				px[x, y] = (255, 0, 0, 255)
	out = io.BytesIO()
	im.save(out, format='WEBP', quality=quality, lossless=noisy)
	return out.getvalue()

BIG = make_webp(noisy=True)
SMALL = make_webp(noisy=False)
print(f'test fixture sizes: big={len(BIG)} bytes, small={len(SMALL)} bytes')
assert len(BIG) > SIGNAL_MAX_STICKER_BYTES, 'fixture is not actually oversized'

class FakeDocument:
	def __init__(self, data, mime_type='image/webp', emoji='🙂'):
		self.data = data
		self.size = len(data)
		self.mime_type = mime_type
		self.attributes = [tl.types.DocumentAttributeSticker(alt=emoji, stickerset=tl.types.InputStickerSetEmpty())]

class FakeSet:
	def __init__(self, count):
		self.hash = 12345
		self.title = 'Test Pack'
		self.short_name = 'test_pack'
		self.count = count

class FakePack:
	def __init__(self, documents):
		self.set = FakeSet(len(documents))
		self.documents = documents

class FakeTgClient:
	"""Records peak concurrency so we can prove the download limiter works."""
	def __init__(self, pack, flood_first_n=0):
		self.pack = pack
		self.in_flight = 0
		self.peak_in_flight = 0
		self.flood_budget = flood_first_n

	async def __call__(self, request):
		if isinstance(request, tl.functions.messages.GetStickerSetRequest):
			return self.pack
		raise AssertionError(f'unexpected request {request!r}')

	async def iter_download(self, document):
		self.in_flight += 1
		self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
		try:
			await anyio.sleep(0.005)
			if self.flood_budget > 0:
				self.flood_budget -= 1
				raise telethon.errors.FloodWaitError(request=None)
			yield document.data
		finally:
			self.in_flight -= 1

class FakeDb:
	def __init__(self): self.rows = []
	async def fetchone(self, *a): return None
	async def execute(self, *a): self.rows.append(a)

class FakeStickersClient:
	def __init__(self): self.uploaded = None
	def get_min_wait_time(self, amount=1): return 0
	async def upload_pack(self, pack):
		self.uploaded = pack
		# mimic Signal-Server's own validation
		assert pack.nb_stickers_with_cover <= 201, 'too many stickers for the form endpoint'
		for s in pack.stickers:
			assert s is not None, 'None sticker in pack'
			enc = 16 + (len(s.image_data) // 16 + 1) * 16 + 32
			assert enc <= 301 * 1024, f'sticker {s.id} too big: {len(s.image_data)} plain / {enc} encrypted'
		return ('a' * 32, 'b' * 64)

async def run_convert(documents, **client_kwargs):
	db, tgc, sc = FakeDb(), FakeTgClient(FakePack(documents), **client_kwargs), FakeStickersClient()
	out = []
	async for item in convert_pack_interactive(db, tgc, sc, convert_to_signal, 'test_pack'):
		out.append(item)
	return out, tgc, sc

async def main():
	failures = []
	def check(name, cond, detail=''):
		print(('  PASS  ' if cond else '  FAIL  ') + name + (f'   {detail}' if detail else ''))
		if not cond: failures.append(name)

	print('\n[1] parse_link')
	for link, expect in [
		('https://t.me/addstickers/bigbillhells', ('bigbillhells',)),
		('https://t.me/addstickers/vlpn_by_one_step_sticker_bot', ('vlpn_by_one_step_sticker_bot',)),
		('https://telegram.me/addstickers/foo/', ('foo',)),
		('https://www.t.me/addstickers/foo', ('foo',)),
		('tg://addstickers?set=foo', ('foo',)),
	]:
		conv, info = parse_link(link)
		check(f'{link} -> {info}', info == expect and conv is convert_to_signal)
	conv, info = parse_link('https://signal.art/addstickers/#pack_id=aa&pack_key=bb')
	check('signal.art link', info == ('aa', 'bb') and conv is glue.convert_to_telegram)
	for bad in ['https://example.com/x', 'not a link', 'https://t.me/addstickers/']:
		try:
			parse_link(bad); check(f'rejects {bad!r}', False)
		except ValueError:
			check(f'rejects {bad!r}', True)

	print('\n[2] classify_pack')
	check('static', classify_pack([FakeDocument(SMALL)])[0] == 'static')
	check('video/webm', classify_pack([FakeDocument(b'x', 'video/webm')])[0] == 'video')
	check('tgs', classify_pack([FakeDocument(b'x', 'application/x-tgsticker')])[0] == 'animated')
	check('unknown', classify_pack([FakeDocument(b'x', 'application/pdf')])[0] == 'unknown')

	print('\n[3] oversized sticker re-encoding (the >300 KiB case)')
	fitted = await glue.fit_signal_sticker(BIG)
	check(f'{len(BIG)} B -> {len(fitted)} B, under limit', len(fitted) <= SIGNAL_MAX_STICKER_BYTES)
	check('still a valid image', PIL.Image.open(io.BytesIO(fitted)).size == (512, 512),
	      f'{PIL.Image.open(io.BytesIO(fitted)).format} {PIL.Image.open(io.BytesIO(fitted)).size}')
	unchanged = await glue.fit_signal_sticker(SMALL)
	check('small sticker passes through untouched', unchanged is SMALL)

	print('\n[4] large pack: 120 stickers, all oversized (the reported failure)')
	docs = [FakeDocument(BIG, emoji='😀') for _ in range(120)]
	out, tgc, sc = await run_convert(docs)
	check('yielded in-progress then result', len(out) == 2, str([o[0] for o in out]))
	check('result is a signal pack link', out[-1][0] is True and len(out[-1][1]) == 3, str(out[-1]))
	check('all 120 stickers uploaded', len(sc.uploaded.stickers) == 120)
	check(f'download concurrency capped (peak={tgc.peak_in_flight})',
	      tgc.peak_in_flight <= glue.TG_DOWNLOAD_CONCURRENCY)
	check('every sticker under Signal limit',
	      all(len(s.image_data) <= SIGNAL_MAX_STICKER_BYTES for s in sc.uploaded.stickers))

	print('\n[5] set.count lying about the document count')
	docs = [FakeDocument(SMALL) for _ in range(5)]
	pack = FakePack(docs); pack.set.count = 50  # Telegram claims 50, sent 5
	db, tgc, sc = FakeDb(), FakeTgClient(pack), FakeStickersClient()
	out = [i async for i in convert_pack_interactive(db, tgc, sc, convert_to_signal, 'test_pack')]
	check('uses documents, not set.count', sc.uploaded is not None and len(sc.uploaded.stickers) == 5,
	      str(out[-1]))

	print('\n[6] flood waits are retried, not fatal')
	docs = [FakeDocument(SMALL) for _ in range(10)]
	out, tgc, sc = await run_convert(docs, flood_first_n=4)
	check('survived 4 flood waits', out[-1][0] is True, str(out[-1]))
	check('all stickers present', len(sc.uploaded.stickers) == 10)

	print('\n[7] unsupported packs give a real message, not an internal error')
	for mime, kind in [('video/webm', 'video'), ('application/x-tgsticker', 'animated')]:
		out, _, sc = await run_convert([FakeDocument(b'x' * 100, mime)])
		msg = out[-1][1]
		check(f'{kind}: friendly message', isinstance(msg, str) and sc.uploaded is None, repr(msg))

	print('\n[8] too many stickers for Signal')
	out, _, sc = await run_convert([FakeDocument(SMALL) for _ in range(SIGNAL_MAX_STICKERS + 1)])
	check('rejected before upload', sc.uploaded is None and 'top out' in out[-1][1], repr(out[-1][1]))

	print('\n[9] empty pack')
	out, _, sc = await run_convert([])
	check('handled', sc.uploaded is None and isinstance(out[-1][1], str), repr(out[-1][1]))

	print('\n[10] exactly at the Signal limit (200) still works')
	out, _, sc = await run_convert([FakeDocument(SMALL) for _ in range(SIGNAL_MAX_STICKERS)])
	check('200 stickers converted', out[-1][0] is True and len(sc.uploaded.stickers) == 200)

	print()
	if failures:
		print(f'{len(failures)} FAILURE(S): {failures}'); sys.exit(1)
	print('all checks passed')

anyio.run(main)
