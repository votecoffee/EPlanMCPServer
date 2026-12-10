"""Render the project's editable circuit-mark logo and GitHub preview."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def main():
    output = Path(__file__).resolve().parents[1] / "docs/assets"
    output.mkdir(parents=True, exist_ok=True)
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <title>EPLAN MCP Server circuit mark</title>
  <rect width="256" height="256" rx="52" fill="#0b1323"/>
  <path d="M72 64v128m0-128h102m-102 64h78m-78 64h102" fill="none" stroke="#50dec4" stroke-width="18" stroke-linecap="round" stroke-linejoin="round"/>
  <g fill="#0b1323" stroke="#50dec4" stroke-width="12"><circle cx="182" cy="64" r="16"/><circle cx="158" cy="128" r="16"/><circle cx="182" cy="192" r="16"/></g>
</svg>
"""
    (output / "logo.svg").write_text(svg, encoding="utf-8", newline="\n")
    logo = Image.new("RGBA", (1024, 1024))
    draw = ImageDraw.Draw(logo)
    draw.rounded_rectangle((0, 0, 1023, 1023), radius=208, fill="#0b1323")
    for end, y in ((728, 256), (632, 512), (728, 768)):
        draw.line((288, y, end, y), fill="#50dec4", width=72)
        draw.ellipse((end - 64, y - 64, end + 64, y + 64), fill="#0b1323", outline="#50dec4", width=48)
    draw.line((288, 256, 288, 768), fill="#50dec4", width=72)
    for y in (256, 768):
        draw.ellipse((252, y - 36, 324, y + 36), fill="#50dec4")
    logo = logo.resize((512, 512), Image.Resampling.LANCZOS)
    logo.save(output / "logo.png")
    logo.save(output / "logo.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    image = Image.new("RGB", (1280, 640), "#0b1323")
    draw = ImageDraw.Draw(image)
    for x in range(0, 1280, 40):
        draw.line((x, 0, x, 640), fill="#102037")
    for y in range(0, 640, 40):
        draw.line((0, y, 1280, y), fill="#102037")
    image.paste(logo.resize((170, 170)), (72, 74), logo.resize((170, 170)))
    fonts = Path("C:/Windows/Fonts")
    bold = ImageFont.truetype(str(fonts / "segoeuib.ttf"), 62)
    body = ImageFont.truetype(str(fonts / "segoeui.ttf"), 30)
    small = ImageFont.truetype(str(fonts / "segoeui.ttf"), 22)
    draw.text((280, 96), "EPLAN MCP Server", font=bold, fill="white")
    draw.text((283, 181), "Local drawing & export intelligence", font=body, fill="#9eb9d4")
    draw.line((76, 302, 1200, 302), fill="#29465d", width=2)
    draw.text(
        (76, 344),
        "Devices. IP addresses. I/O. Power. Air.",
        font=ImageFont.truetype(str(fonts / "segoeuib.ttf"), 42),
        fill="#62e4c8",
    )
    draw.text((78, 419), "Traceable evidence from engineering exports", font=body, fill="#e3eef8")
    draw.text((78, 474), "Windows export viewer  /  CLI  /  MCP", font=body, fill="#9eb9d4")
    draw.text((78, 571), "github.com/votecoffee/EPlanMCPServer", font=small, fill="#8fa9c6")
    draw.text(
        (823, 575),
        "Independent, community-built project",
        font=ImageFont.truetype(str(fonts / "segoeui.ttf"), 18),
        fill="#8fa9c6",
    )
    image.save(output / "social-preview.png", optimize=True)


if __name__ == "__main__":
    main()
