import io
import gzip
import random
import inspect
import builtins
import logging
import textwrap
import urllib.parse

import anyio
import anyio.to_thread
import humanize
import telethon.utils
import telethon.errors
from signalstickers_client import models as signal_models
from signalstickers_client.errors import HTTPException as SignalHTTPException
#from lottie.importers.core import import_tgs
from telethon import tl
import PIL.Image

from .stickers_client import RateLimited, ServerRateLimited

#from .apng import export_apng

logger = logging.getLogger(__name__)

THREAD_LIMITER = None

# Signal-Server refuses to hand out an upload form for more than 201 objects
# (200 stickers plus a cover). See StickerController.getStickersForm:
# https://github.com/signalapp/Signal-Server/blob/main/service/src/main/java/org/whispersystems/textsecuregcm/controllers/StickerController.java
SIGNAL_MAX_STICKERS = 200

# Signal-Server signs each sticker's upload policy for 301 KiB, and says in a comment that
# the spare kibibyte is there to cover our encryption overhead (a 16 byte IV, up to 16 bytes
# of PKCS#7 padding and a 32 byte HMAC). So 300 KiB is the real budget for the image itself.
# Telegram allows its stickers to be up to 512 KiB, so the difference has to be re-encoded away.
SIGNAL_MAX_STICKER_BYTES = 300 * 1024

# The manifest holds the title, the author and every sticker's emoji, so it's the other
# thing that grows with the pack. Signal-Server signs its upload policy for 10 KiB.
SIGNAL_MAX_MANIFEST_BYTES = 10 * 1024

# Signal stickers are 512×512, same as Telegram's.
STICKER_DIMENSIONS = (512, 512)

# Asking Telegram for all 120 stickers of a big pack at once earns us FLOOD_WAITs and
# dropped connections, which is what used to make large packs fail. Take them in sips.
TG_DOWNLOAD_CONCURRENCY = 6
TG_DOWNLOAD_ATTEMPTS = 4
TG_FLOOD_WAIT_RETRIES = 5
# If Telegram wants us to wait longer than this, give up and tell the user rather than
# holding the conversation open for an unbounded amount of time.
TG_MAX_FLOOD_WAIT = 5 * 60

TGS_MIME_TYPE = 'application/x-tgsticker'
VIDEO_MIME_TYPES = frozenset({'video/webm', 'video/mp4'})
STATIC_MIME_TYPES = frozenset({'image/webp', 'image/png', 'image/jpeg'})

# Yes, this is kind of a jank API. No, I don't really care :)
async def convert_link_interactive(db, tg_client, stickers_client, link):
	try:
		converter, pack_info = parse_link(link)
	except ValueError:
		yield False, 'Invalid sticker pack link provided. Run /start for help.'
		return

	async for is_link, message in convert_pack_interactive(db, tg_client, stickers_client, converter, *pack_info):
		logger.debug('convert_link_interactive: %r', message)
		yield is_link, message

IN_PROGRESS = object()

# Errors whose message is meant for the person who sent us the pack.
FRIENDLY_ERRORS = (ValueError, NotImplementedError, RateLimited)

# When more than one task in a task group fails, anyio bundles the failures up instead of
# re-raising a single one. On anyio 3 that bundle is a BaseException, so it sails straight
# past `except Exception` handlers — which is easy to hit on a big pack, where a whole
# batch of stickers can fail at once.
EXCEPTION_GROUPS = tuple(
	group for group in (
		getattr(anyio, 'ExceptionGroup', None),  # anyio 3
		getattr(builtins, 'BaseExceptionGroup', None),  # Python 3.11+ / anyio 4
	)
	if group is not None
)

def flatten_exceptions(exc):
	"""Yield the individual exceptions inside a (possibly nested) exception group."""
	if EXCEPTION_GROUPS and isinstance(exc, EXCEPTION_GROUPS):
		for nested in exc.exceptions:
			yield from flatten_exceptions(nested)
	else:
		yield exc

async def convert_pack_interactive(db, tg_client, stickers_client, converter, *pack_info):
	in_progress_message = (
		f'Converting this pack to {"Signal" if converter is convert_to_signal else "Telegram"}. '
		'Hold on tight…'
	)

	# This seems like a pretty strange thing to do. Allow me to explain.
	# Converter functions are async generators which are expected to either raise an error,
	# or yield IN_PROGRESS. If they yield, then that means that all checks passed and the conversion
	# has begun. The last thing they should yield is the resulting link.
	started = False
	try:
		async for response in converter(db, tg_client, stickers_client, *pack_info):
			if response is IN_PROGRESS:
				started = True
				yield False, in_progress_message
			else:
				yield response
	except FRIENDLY_ERRORS as exc:
		yield False, exc.args[0]
	except EXCEPTION_GROUPS as exc:
		logger.warning('Several tasks failed while converting a pack: %r', exc)
		causes = list(flatten_exceptions(exc))
		friendly = next((cause for cause in causes if isinstance(cause, FRIENDLY_ERRORS)), None)
		if friendly is not None:
			yield False, friendly.args[0]
			return
		# Re-raise one real error, so the bot's `except Exception` handler can see it.
		raise causes[0]

def parse_link(link: str):
	parsed = urllib.parse.urlparse(link.strip())
	netloc = parsed.netloc.lower().removeprefix('www.')
	# TODO deduplicate this mess
	try:
		if parsed.scheme in ('http', 'https'):
			if netloc in ('t.me', 'telegram.me', 'telegram.dog'):
				pack_info = (tg_short_name_from_path(parsed.path),)
				converter = convert_to_signal
			elif netloc == 'signal.art':
				query = dict(urllib.parse.parse_qsl(parsed.fragment))
				pack_info = query['pack_id'], query['pack_key']
				converter = convert_to_telegram
			else:
				raise ValueError
		elif parsed.scheme == 'tg':
			# tg://addstickers?set=name puts the name in the query string, not the path
			query = dict(urllib.parse.parse_qsl(parsed.query))
			pack_info = (query.get('set') or query.get('emoji') or tg_short_name_from_path(parsed.path),)
			converter = convert_to_signal
		elif parsed.scheme == 'sgnl':
			query = dict(urllib.parse.parse_qsl(parsed.query or parsed.fragment))
			pack_info = query['pack_id'], query['pack_key']
			converter = convert_to_telegram
		else:
			raise ValueError
	except KeyError:
		raise ValueError

	if not all(pack_info):
		raise ValueError

	return converter, pack_info

# t.me/addstickers/<name> for sticker packs, t.me/addemoji/<name> for custom emoji packs
TG_PACK_PATH_PREFIXES = ('addstickers', 'addemoji')

def tg_short_name_from_path(path: str) -> str:
	parts = [part for part in path.split('/') if part]
	if len(parts) == 2 and parts[0].lower() in TG_PACK_PATH_PREFIXES:
		return parts[1]
	# tg://addstickers/<name> keeps the prefix in the netloc, so the name is all we get
	if len(parts) == 1 and parts[0].lower() not in TG_PACK_PATH_PREFIXES:
		return parts[0]
	return ''

# Telethon grew a required `hash` argument on messages.getStickerSet when it moved past
# layer 133, so work out which flavour we're linked against instead of pinning the library.
_GET_STICKER_SET_TAKES_HASH = 'hash' in inspect.signature(
	tl.functions.messages.GetStickerSetRequest.__init__
).parameters

async def get_sticker_set(tg_client, input_sticker_set):
	"""Fetch a sticker set. Raises telethon.errors.StickersetInvalidError if it doesn't exist."""
	if _GET_STICKER_SET_TAKES_HASH:
		# 0 means "I have nothing cached, send me the whole thing"
		request = tl.functions.messages.GetStickerSetRequest(input_sticker_set, hash=0)
	else:
		request = tl.functions.messages.GetStickerSetRequest(input_sticker_set)

	return await tg_client(request)

def classify_pack(documents):
	"""Return (kind, mime_types) for a Telegram pack's documents.

	`StickerSet.animated` and `StickerSet.videos` only exist on some Telegram layers
	(and are gone again on current ones), so go by what the documents actually are.
	"""
	mime_types = {getattr(document, 'mime_type', None) for document in documents}

	if mime_types & VIDEO_MIME_TYPES:
		return 'video', mime_types
	if TGS_MIME_TYPE in mime_types:
		return 'animated', mime_types
	if mime_types - STATIC_MIME_TYPES:
		return 'unknown', mime_types

	return 'static', mime_types

async def convert_to_signal(db, tg_client, stickers_client, pack):
	rl_wait = stickers_client.get_min_wait_time()
	if rl_wait:
		raise RateLimited(
			"Signal told me to slow down. Looks like I've been a bit too popular lately 🥴\n"
			f"Try again in about {humanize.naturaltime(stickers_client.get_min_wait_time(), future=True)}."
		)

	if isinstance(pack, str):
		input_sticker_set = tl.types.InputStickerSetShortName(short_name=pack)
	else:
		input_sticker_set = pack

	try:
		tg_pack = await get_sticker_set(tg_client, input_sticker_set)
	except telethon.errors.StickersetInvalidError:
		raise ValueError('Sticker pack not found.')

	row = await db.fetchone(
		"""
		SELECT signal_pack_id, signal_pack_key
		FROM packs
		WHERE tg_hash = ?
		""",
		tg_pack.set.hash,
	)
	if row:
		yield True, (*map(bytes.hex, row), tg_pack_url(tg_pack.set.short_name))
		return

	# set.count is what Telegram *claims* is in the pack; documents is what it actually sent us.
	# Trusting count used to leave None holes in the pack we handed to Signal.
	documents = list(tg_pack.documents)
	if not documents:
		raise ValueError('That sticker pack looks empty, so there was nothing for me to convert.')

	kind, mime_types = classify_pack(documents)
	if kind == 'animated':
		raise NotImplementedError('Animated packs are not supported yet.')
	if kind == 'video':
		raise NotImplementedError(
			'That’s a video sticker pack, and Signal has no video stickers to convert it into. Sorry!'
		)
	if kind == 'unknown':
		logger.warning('Pack %s has unexpected mime types %r', tg_pack.set.short_name, mime_types)
		raise NotImplementedError(
			"I don't know how to convert the stickers in that pack. Sorry!"
		)

	if len(documents) > SIGNAL_MAX_STICKERS:
		raise ValueError(
			f'That pack has {len(documents)} stickers, but Signal packs top out at {SIGNAL_MAX_STICKERS}. '
			'Sorry!'
		)

	yield IN_PROGRESS

	signal_pack = signal_models.LocalStickerPack()
	signal_pack.title = tg_pack.set.title
	signal_pack.stickers = [None] * len(documents)
	signal_pack.author = tg_pack_url(tg_pack.set.short_name)

	# TODO fix cover downloading
	limiter = anyio.CapacityLimiter(TG_DOWNLOAD_CONCURRENCY)
	async with anyio.create_task_group() as tg:
		for i, tg_sticker in enumerate(documents):
			tg.start_soon(add_tg_sticker, tg_client, signal_pack, i, tg_sticker, limiter)

	# Belt and braces: Signal's uploader would explode on a None sticker anyway,
	# and it'd do it after burning one of our rate limited pack slots.
	if any(sticker is None for sticker in signal_pack.stickers):
		raise ValueError('I couldn’t download every sticker in that pack. Try again in a bit?')

	fit_signal_manifest(signal_pack)

	try:
		pack_info = await stickers_client.upload_pack(signal_pack)
	except (RateLimited, ServerRateLimited):
		raise RateLimited(
			"Signal told me to slow down. Looks like I've been a bit too popular lately 🥴\n"
			f"Try again in about {humanize.naturaltime(stickers_client.get_min_wait_time(), future=True)}."
		)
	except SignalHTTPException as exc:
		logger.error(
			'Signal rejected pack %s (%s stickers, %s bytes): %s',
			tg_pack.set.short_name,
			len(signal_pack.stickers),
			sum(len(sticker.image_data) for sticker in signal_pack.stickers),
			exc,
			exc_info=exc,
		)
		raise ValueError(
			f'Signal’s sticker server turned that pack down (HTTP {exc.status_code}). '
			'If it keeps happening, the pack may be too big for Signal to accept.'
		)

	await db.execute(
		"""
		INSERT INTO packs (tg_hash, signal_pack_id, signal_pack_key)
		VALUES (?, ?, ?)
		ON CONFLICT DO NOTHING
		""",
		tg_pack.set.hash, *map(bytes.fromhex, pack_info),
	)

	yield True, (*pack_info, tg_pack_url(tg_pack.set.short_name))

async def add_tg_sticker(
	tg_client, signal_pack: signal_models.LocalStickerPack, sticker_id: int, tg_sticker, limiter=None,
):
	signal_sticker = signal_models.Sticker()
	signal_sticker.id = sticker_id
	signal_sticker.emoji = next(
		(
			attr.alt
			for attr in tg_sticker.attributes
			if isinstance(attr, tl.types.DocumentAttributeSticker)
		),
		'',
	)

	if limiter is None:
		limiter = anyio.CapacityLimiter(1)

	async with limiter:
		logger.debug('Downloading sticker %s (%s)', sticker_id, signal_sticker.emoji)
		data = await download_tg_sticker(tg_client, tg_sticker)
		logger.debug('Downloaded sticker %s (%s)', sticker_id, signal_sticker.emoji)

	if tg_sticker.mime_type == TGS_MIME_TYPE:
		logger.debug('Converting %s to APNG', signal_sticker.emoji)
		image_data = (await convert_tgs_to_apng(data)).getvalue()
	elif tg_sticker.mime_type in STATIC_MIME_TYPES:
		image_data = await fit_signal_sticker(data.getvalue())
	else:
		raise RuntimeError('unexpected image type', tg_sticker.mime_type, 'found in pack')

	signal_sticker.image_data = image_data

	signal_pack.stickers[sticker_id] = signal_sticker

async def download_tg_sticker(tg_client, tg_sticker) -> io.BytesIO:
	"""Download one sticker, retrying through the flood waits big packs tend to provoke.

	Flood waits get their own budget, because sitting one out isn't a failed attempt —
	it's Telegram telling us exactly how long to back off for.
	"""
	attempts_left = TG_DOWNLOAD_ATTEMPTS
	flood_waits_left = TG_FLOOD_WAIT_RETRIES

	while True:
		try:
			data = io.BytesIO()
			async for chunk in tg_client.iter_download(tg_sticker):
				data.write(chunk)
			data.seek(0)
			return data
		except telethon.errors.FloodWaitError as exc:
			if exc.seconds > TG_MAX_FLOOD_WAIT or flood_waits_left <= 0:
				raise ValueError(
					'Telegram is rate limiting me pretty hard right now. '
					f'Try again in about {humanize.naturaltime(exc.seconds, future=True)}.'
				)
			flood_waits_left -= 1
			logger.warning('Flood wait of %ss while downloading a sticker, sleeping', exc.seconds)
			await anyio.sleep(exc.seconds + 1)
		except (telethon.errors.RPCError, TimeoutError, OSError) as exc:
			attempts_left -= 1
			if attempts_left <= 0:
				raise
			logger.warning(
				'Sticker download failed (%s attempts left), retrying: %r', attempts_left, exc,
			)
			await anyio.sleep(2 ** (TG_DOWNLOAD_ATTEMPTS - attempts_left))

def fit_signal_manifest(signal_pack: signal_models.LocalStickerPack):
	"""Keep the pack manifest inside Signal's 10 KiB budget.

	Telegram lets a sticker's alt text be several emoji long, which adds up over a
	200 sticker pack, so trim it back to one before giving up on the pack entirely.
	"""
	if len(signal_pack.manifest) <= SIGNAL_MAX_MANIFEST_BYTES:
		return

	logger.warning('Manifest is over %s bytes, trimming emoji', SIGNAL_MAX_MANIFEST_BYTES)
	for sticker in signal_pack.stickers:
		if sticker.emoji:
			sticker.emoji = sticker.emoji[0]

	if len(signal_pack.manifest) > SIGNAL_MAX_MANIFEST_BYTES:
		raise ValueError('That pack’s title and emoji are too big for Signal to store. Sorry!')

async def fit_signal_sticker(image_data: bytes) -> bytes:
	"""Re-encode a Telegram sticker so that Signal's 300 KiB per-sticker limit will accept it."""
	if len(image_data) <= SIGNAL_MAX_STICKER_BYTES:
		return image_data

	logger.debug('Sticker is %s bytes, re-encoding to fit Signal', len(image_data))
	return await anyio.to_thread.run_sync(_fit_signal_sticker, image_data)

def _fit_signal_sticker(image_data: bytes) -> bytes:
	with PIL.Image.open(io.BytesIO(image_data)) as im:
		im = im.convert('RGBA')

	if im.width > STICKER_DIMENSIONS[0] or im.height > STICKER_DIMENSIONS[1]:
		im.thumbnail(STICKER_DIMENSIONS, PIL.Image.LANCZOS)

	# Walk the quality down first, and only start shrinking the image if that isn't enough.
	for scale in (1, 0.75, 0.5):
		if scale == 1:
			candidate = im
		else:
			candidate = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), PIL.Image.LANCZOS)

		for quality in (90, 80, 70, 60, 50, 40, 30, 20):
			out = io.BytesIO()
			candidate.save(out, format='WEBP', quality=quality, method=6)
			if out.tell() <= SIGNAL_MAX_STICKER_BYTES:
				logger.debug('Re-encoded sticker to %s bytes (scale %s, quality %s)', out.tell(), scale, quality)
				return out.getvalue()

	raise ValueError('One of the stickers in that pack is too big for Signal and I couldn’t shrink it enough.')

async def convert_tgs_to_apng(data):
	global THREAD_LIMITER

	decompressed = io.BytesIO()
	with gzip.open(data) as gz:
		decompressed.write(gz.read())

	decompressed.seek(0)
	del data

	apng = io.BytesIO()
	anim = import_tgs(decompressed)
	# make sure we share the same thread limiter so that no more than one thread is used for APNG conversion
	# globally
	# otherwise we get OOM-killed lmao
	if THREAD_LIMITER is None:
		THREAD_LIMITER = anyio.CapacityLimiter(1)
	await anyio.to_thread.run_sync(export_apng, anim, apng, limiter=THREAD_LIMITER)
	return apng

async def convert_to_telegram(_, tg_client, stickers_client, pack_id, pack_key):
	# first make sure it's a valid sticker pack
	try:
		pack = await stickers_client.get_pack_metadata(pack_id, pack_key)
	except Exception:
		raise ValueError('Sticker pack not found.')

	stickers = []

	# make sure we haven't already converted this one
	# this _by_<bot username> suffix is mandatory
	tg_short_name = f'signal_{pack_id}_by_{tg_client.user.username}'

	try:
		await get_sticker_set(tg_client, tl.types.InputStickerSetShortName(tg_short_name))
	except telethon.errors.StickersetInvalidError:
		pass
	else:
		raise ValueError('This sticker pack has been converted before as ' + tg_pack_url(tg_short_name))

	yield IN_PROGRESS

	limiter = anyio.CapacityLimiter(TG_DOWNLOAD_CONCURRENCY)

	async def download_sticker(sticker):
		async with limiter:
			sticker.image_data = await stickers_client.download_sticker(sticker.id, pack_id, pack_key)

	async with anyio.create_task_group() as tg:
		tg.start_soon(download_sticker, pack.cover)
		for sticker in pack.stickers:
			tg.start_soon(download_sticker, sticker)

	# used to do this in parallel but that just caused a lot of rate-limiting
	for sticker in pack.stickers:
		stickers.append(await convert_signal_sticker(tg_client, sticker))

	title = pack.title
	if pack.author:
		title += f' by {pack.author}'
	if len(title) > 64:
		title = pack.title
	if len(title) > 64:
		title = textwrap.shorten(title, 64, placeholder=' …')

	try:
		tg_pack = await tg_client(tl.functions.stickers.CreateStickerSetRequest(
			# this user id can be anyone but it has to not be a bot
			user_id=tg_client.sticker_set_owner,
			title=title,
			short_name=tg_short_name,
			stickers=stickers,
			thumb=pack.cover and await upload_document(
				tg_client,
				'image/png',
				await img_to_png(pack.cover.image_data, thumbnail=True)
			),
		))
	except telethon.errors.ShortnameOccupyFailedError:
		# handle a race condition occurring when the same pack is sent to us to convert to signal twice
		raise ValueError('This sticker pack has been converted before as ' + tg_pack_url(tg_short_name))

	yield True, tg_pack_url(tg_pack.set.short_name)

async def convert_signal_sticker(tg_client, signal_sticker):
	return tl.types.InputStickerSetItem(
		document=await upload_document(tg_client, 'image/png', await img_to_png(signal_sticker.image_data)),
		emoji=signal_sticker.emoji,
	)

async def upload_document(tg_client, mime_type: str, data: bytes):
	media = await tg_client(tl.functions.messages.UploadMediaRequest('me', await tg_client.upload_file(data)))
	return telethon.utils.get_input_document(media)

def signal_pack_url(pack_id, pack_key):
	if isinstance(pack_id, bytes): pack_id = pack_id.hex()
	if isinstance(pack_key, bytes): pack_key = pack_key.hex()
	return f'https://signal.art/addstickers/#pack_id={pack_id}&pack_key={pack_key}'

def tg_pack_url(short_name):
	domain = random.choices(('t.me', 'telegram.dog'), weights=(0.875, 0.125))[0]
	return f'https://{domain}/addstickers/{short_name}'

# Telegram won't take a sticker document larger than this.
TG_MAX_STICKER_BYTES = 512 * 1024

async def img_to_png(image_data: bytes, *, thumbnail=False) -> bytes:
	return await anyio.to_thread.run_sync(_img_to_png, image_data, thumbnail)

def _img_to_png(image_data: bytes, thumbnail=False) -> bytes:
	input = io.BytesIO(image_data)
	input.seek(0)
	im = PIL.Image.open(input)
	if thumbnail:
		# normally this would distort the image, but we assume that all stickers are square anyway
		im = im.resize((100, 100))
	out = io.BytesIO()
	im.save(out, format='PNG')
	if not thumbnail and out.tell() > TG_MAX_STICKER_BYTES:
		# PNG is lossless, so a busy 512×512 sticker can come out bigger than Telegram allows
		im = im.convert('RGBA')
		for scale in (0.75, 0.5, 0.375):
			out = io.BytesIO()
			im.resize(
				(max(1, round(im.width * scale)), max(1, round(im.height * scale))), PIL.Image.LANCZOS,
			).save(out, format='PNG', optimize=True)
			if out.tell() <= TG_MAX_STICKER_BYTES:
				break
	del input
	return out.getvalue()

async def propose_to_signalstickers_dot_org(http, metadata: dict, *, token, signalstickers_baseurl):
	r = await http.put(
		f'{signalstickers_baseurl}/v1/contribute/',
		json=dict(pack=metadata),
		headers={'X-Auth-Token': token},
		timeout=60,
	)
	return r.status_code, r.json()
