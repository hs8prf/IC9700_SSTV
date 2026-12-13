import argparse
from array import array
from itertools import islice
import sys
import wave

from PIL import Image, ImageDraw, ImageFont, ImageOps
from pysstv.color import MartinM1, PD120, PD290, Robot36, ScottieS1


MODES = {
    "Robot36": (Robot36, "Robot 36", 36),
    "MartinM1": (MartinM1, "Martin M1", 115),
    "ScottieS1": (ScottieS1, "Scottie S1", 110),
    "PD120": (PD120, "PD120", 126),
    "PD290": (PD290, "PD290", 290),
}
RATE = 48_000


def prepare_image(source, mode, callsign, labels=()):
    with Image.open(source) as image:
        frame = image.convert("RGB")
    if mode is not None:
        encoder, _, _ = MODES[mode]
        frame = ImageOps.pad(
            frame, (encoder.WIDTH, encoder.HEIGHT),
            Image.Resampling.LANCZOS, color="black",
        )
    lines = [(callsign, 22)] if callsign else []
    lines.extend((label, 14) for label in labels if label)
    if not lines:
        return frame

    draw = ImageDraw.Draw(frame)
    scale = min(frame.width / 320, frame.height / 240)
    margin = max(1, round(6 * scale))
    gap = max(1, round(4 * scale))
    text_width = max(1, frame.width - 4 * margin)
    measured = []
    for text, size in lines:
        font_size = max(1, round(size * scale))
        font = ImageFont.load_default(size=font_size)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        if right - left > text_width:
            font = ImageFont.load_default(size=max(1, int(font_size * text_width / (right - left))))
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        measured.append((text, font, left, top, right - left, bottom - top))

    panel_width = max(line[4] for line in measured) + 2 * margin
    panel_height = sum(line[5] for line in measured) + gap * (len(measured) - 1) + 2 * margin
    bottom = frame.height - margin
    top = bottom - panel_height
    draw.rounded_rectangle((margin, top, margin + panel_width, bottom), radius=gap, fill="black")
    cursor = top + margin
    for text, font, left, top, _, height in measured:
        draw.text((2 * margin - left, cursor - top), text, font=font, fill="white")
        cursor += height + gap
    return frame


def write_wav(source, destination, mode, callsign, level, labels=()):
    frame = prepare_image(source, mode, callsign, labels)
    encoder = MODES[mode][0](frame, RATE, 16)
    samples = iter(encoder.gen_values())
    peak = round(32767 * level / 100)
    with wave.open(destination, "wb") as output:
        output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        while chunk := array("h", (round(sample * peak) for sample in islice(samples, RATE))):
            if sys.byteorder == "big":
                chunk.byteswap()
            output.writeframesraw(chunk.tobytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("level", type=int, choices=range(5, 101), metavar="5-100")
    parser.add_argument("--callsign", default="")
    parser.add_argument("--label", action="append", default=[])
    args = parser.parse_args()
    write_wav(args.source, args.destination, args.mode, args.callsign, args.level, args.label)
