"""Genererer merkevareikonet til Effektvakt.

Motivet: tre stigende søyler under en markert takstrek. Mellomrommet opp til
streken er sikkerhetsmarginen - vakten holder forbruket under taket, med
klaring. Tegnes i 2048 og nedskaleres med LANCZOS, som gir ren kantutjevning
uten å måtte tegne antialiasing selv.

    python tools/make_icon.py
"""

from PIL import Image, ImageDraw

SS = 2048          # supersampling-oppløsning
MARGIN = 128       # trimmet: minimalt tomrom i kantene, jf. brands-kravene

LIGHT = {"bars": ("#7FC4E8", "#3BA3DC", "#0B7CBE"), "ceiling": "#F5A524"}
DARK = {"bars": ("#BAE6FD", "#60C5F1", "#22A6E8"), "ceiling": "#FBBF24"}


def render(palette: dict) -> Image.Image:
    img = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    left, right = MARGIN, SS - MARGIN
    span = right - left

    # Taket: en pille tvers over, tykk nok til å lese som en grense.
    ceiling_top, ceiling_h = 250, 130
    d.rounded_rectangle(
        (left, ceiling_top, right, ceiling_top + ceiling_h),
        radius=ceiling_h // 2,
        fill=palette["ceiling"],
    )

    # Søylene: tre stigende, den høyeste stopper godt under taket.
    bar_w = 440
    gap = (span - 3 * bar_w) // 2
    tops = (1100, 760, 480)
    bottom = SS - MARGIN

    for i, (colour, top) in enumerate(zip(palette["bars"], tops)):
        x0 = left + i * (bar_w + gap)
        d.rounded_rectangle(
            (x0, top, x0 + bar_w, bottom), radius=120, fill=colour
        )

    # Lynet står som gjennomsiktig utsparing i den høyeste søyla: det sier
    # «elektrisitet» uten å legge til et element som konkurrerer om plassen.
    x0 = left + 2 * (bar_w + gap)
    bolt_h = 620
    bolt_w = 300
    bx = x0 + (bar_w - bolt_w) / 2
    by = tops[2] + 150
    pts = [(0.60, 0.00), (0.16, 0.58), (0.46, 0.58),
           (0.38, 1.00), (0.84, 0.40), (0.54, 0.40)]
    d.polygon([(bx + px * bolt_w, by + py * bolt_h) for px, py in pts],
              fill=(0, 0, 0, 0))

    return img


def trim(img: Image.Image, pad_frac: float = 0.04) -> Image.Image:
    """Beskjærer til motivet og sentrerer det med lik marg på alle kanter.

    Brands-kravene ber om minimalt tomrom i kantene. Å regne margen ut fra
    motivets faktiske utstrekning i stedet for å stille den inn for hånd gjør
    at ikonet forblir trimmet også hvis komposisjonen endres senere.
    """
    box = img.getbbox()
    if box is None:
        return img
    content = img.crop(box)
    pad = int(SS * pad_frac)
    inner = SS - 2 * pad
    scale = min(inner / content.width, inner / content.height)
    content = content.resize(
        (round(content.width * scale), round(content.height * scale)),
        Image.LANCZOS,
    )
    out = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    out.paste(content, ((SS - content.width) // 2, (SS - content.height) // 2))
    return out


def main() -> None:
    out = "custom_components/effektvakt/brand"
    for name, palette in (("icon", LIGHT), ("dark_icon", DARK)):
        master = trim(render(palette))
        for size, suffix in ((512, "@2x"), (256, "")):
            master.resize((size, size), Image.LANCZOS).save(
                f"{out}/{name}{suffix}.png", optimize=True
            )
            print(f"  {out}/{name}{suffix}.png  {size}x{size}")


if __name__ == "__main__":
    main()
