# Brand assets

The mark: a house in the shape of the Home Assistant logo (no eaves, rounded
corners) holding a speech ring whose bottom-right corner is squared off, so it
reads as a chat bubble. It is an original drawing, not the Nextcloud Talk logo.

Construction on a 512 grid: the house outline is a pentagon with a corner
radius of 46, stroked at 38. The ring has an outer radius of 102 and a wall of
34; its bottom-right quarter is a corner with a radius of 10.

| Light | Dark | |
| --- | --- | --- |
| `icon.png` (256) / `icon@2x.png` (512) | `dark_icon.png` / `dark_icon@2x.png` | Square icon |
| `logo.png` (958 × 256) / `logo@2x.png` (1916 × 512) | `dark_logo.png` / `dark_logo@2x.png` | Icon with the name "Nextcloud Talk HA" and the line "Home Assistant notifications for Nextcloud Talk" |

Colours, one violet family: house `#4B2888`, ring `#9D6FE3`; on dark
backgrounds house `#AD95E1`, ring `#CCABFE`. In the logo the name is
`#4B2888` with "HA" in the ring colour `#9D6FE3`, and the line below it
`#6E6191`; on dark backgrounds `#EDE6FF`, `#CCABFE` and `#A99BC9`.

The text in the logo is converted to outlines, so it looks the same
everywhere: Liberation Sans Bold for the name and Liberation Sans Regular
for the line below, set exactly as wide as the name.

This folder holds the SVG sources `icon.svg`, `dark_icon.svg`, `logo.svg`
and `dark_logo.svg`. The PNGs are in
[`custom_components/nextcloud_talk/brand/`](../../custom_components/nextcloud_talk/brand/),
where Home Assistant loads them directly (no `home-assistant/brands` PR
needed) and picks the `dark_*` variant in dark mode. hassfest warns about
any other file in that folder, so the sources live here. Regenerate the
PNGs after editing an SVG, for example with
[CairoSVG](https://cairosvg.org/), run from this folder:

```sh
python -c "
import cairosvg
out = '../../custom_components/nextcloud_talk/brand/'
for v in ('icon', 'dark_icon', 'logo', 'dark_logo'):
    for suffix, height in (('', 256), ('@2x', 512)):
        cairosvg.svg2png(url=f'{v}.svg', write_to=f'{out}{v}{suffix}.png', output_height=height)
"
```
