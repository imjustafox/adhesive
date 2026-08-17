# Adhesive

The Signal bot is down currently, until I learn how to use Signal-CLI. However, bidirectional sticker pack conversion seems to work via [the Telegram bot](https://t.me/AdhesiveStickerBot).

Adhesive is a simple bot which converts between Signal and Telegram sticker packs.

![Screenshot of Adhesive (Telegram) in action](tg-screenshot.png)
![Screenshot of Adhesive (Signal) in action](signal-screenshot.png)

## Installation

```py
python3 -m venv .venv
. .venv/bin/activate
pip install -Ur requirements.txt
```

Then copy `config.example.toml` to `config.toml` and fill it out according to the comments.
For your Signal username/password you will need to install [Signal Desktop](https://signal.org/download/) and link it to your phone.

### Getting the API keys

Install Node.JS and npm, then run `npm -C signal-db-key-pull install` followed by `npm -C signal-db-key-pull run start`.
Then run the command it tells you to run to get your credentials.

### Running the bot

To run the bot, run `python -m adhesive.bot`.

### Troubleshooting a pack that won't convert

If someone reports that a particular pack fails, you can ask Telegram what's actually in it:

```
python -m adhesive.inspect_pack https://t.me/addstickers/some_pack
```

It prints the sticker count, the mime types and the file sizes, and says whether the pack
can become a Signal pack. Signal's limits are 200 stickers per pack and 300 KiB per sticker
(stickers over that are re-encoded automatically), and Signal has no video stickers, so
Telegram video (`.webm`) packs can't be converted at all.

### Tests

`python test_glue.py` exercises the conversion logic against a mocked Telegram and Signal,
including the large-pack cases. It needs no config file or credentials.

## Signal bot setup

TODO

## License

© io

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as
published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.
