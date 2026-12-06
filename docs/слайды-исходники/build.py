"""Build the offline presentation from the slide order, stylesheet and fragments."""
import argparse
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=HERE / "slides")
    parser.add_argument("--output", type=Path, default=HERE.parent / "slides.html")
    args = parser.parse_args()
    order = json.loads((SOURCE / "deck.json").read_text())["order"]
    slides = []
    for name in order:
        html = (args.source / f"{name}.html").read_text()
        if f'id="{name}"' not in html:
            raise ValueError(f"У слайда {name} нет своего идентификатора")
        slides.append(re.sub(r"<aside>.*?</aside>", "", html, flags=re.S))
    template = (HERE / "page.html").read_text()
    style = (SOURCE / "deck.css").read_text() + (HERE / "screen.css").read_text()
    args.output.write_text(template.replace("<!-- STYLE -->", style).replace("<!-- SLIDES -->", "\n".join(slides)))

if __name__ == "__main__":
    main()
