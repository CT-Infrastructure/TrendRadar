# Generated artwork

## assets/icon.png
- Date: 2027-01-01
- Tool and model: Codex CLI 0.180.0, built-in image generation / model ID not exposed
- Seed: not supported
- Reference images: none
- Prompt:

```text
Use your built-in image generation tool to create the image described below. Do not draw it with code, and do not edit any files. Afterwards reply with only the absolute path of the generated image.

[STYLE LOCK — completetech]
Clean glossy isometric 3D product illustration, orthographic isometric camera from the front-left. Every scene sits on one rounded-rectangle platform: deep navy (#001F3F) top, ink (#0F172A) sides, a thin glowing sky-blue (#00A7FD) edge line, floating above an empty background with a soft contact shadow. Objects are smooth satin plastic in sky blue (#00A7FD), azure (#0081ED), royal blue (#005ADD) and off-white (#F1F5F9), with small warm-gold (#FFC300) details. Glass parts are frosted translucent blue. Thin gold circuit traces ending in round solder pads link the objects across the platform top. Soft rounded geometry, subtle bevels, bloom on gold details only, key light from the upper left, calm and uncluttered.

[SUBJECT]
Incoming news sheets examined by a magnifier and turned into a rising trend on a chart panel.

[OBJECTS]
Two document sheets with blank ruled lines, one magnifier, one upright royal-blue (#005ADD) bar-chart panel with four rising sky-blue (#00A7FD) bars.

[COMPOSITION]
Isolated platform and objects on one perfectly flat, untextured #F8FAFC background; no floor, grid, gradient, vignette or glow touching the edges; at least 18% empty margin on all sides. Square 1024x1024.

[PALETTE]
Use only these colors: #0F172A, #001F3F, #00A7FD, #0081ED, #005ADD, #FFC300, #F8FAFC, #F1F5F9, #64748B. Gold #FFC300 is for small details only.

[EXCLUSIONS]
No text, letters, numbers, symbols, words, labels, signatures, watermarks, logos, brand marks or interface text; every paper, screen and sign surface stays blank. No light bulb and no cloud. No people, human faces or human hands. No photorealism, no clutter, no extra objects.
Create exactly ONE finished square icon, not a collage or sheet. Keep a compact silhouette that stays recognizable at 48 pixels.
```

- Images requested: 1 per run; second round of four runs; selected: 2 (reason: first candidate to pass every check)
- First round: none of its four candidates was usable. Three missed the 10% margin, and the fourth failed the contrast check once its white chart panel was cut out correctly. The second round asked for a royal-blue chart panel and wider margins.
- Source: Codex session `01a2d424-0c11-7940-9495-d86b91375a93`, file `exec-6814d907-27ae-457e-b192-b558e12ffc40.png`
- Post-processing: flat background removed from the edges inward (tolerance 5 of 255 per channel, 0.7 px feather), then showcase.py 1.0.0 `content icon normalize`; output sha256 `15b284e7e6bdd8dbaec3e7b70d1707964f5fa4fc55f1566ccf63ab354da6164f`; 56.7 KB

`docs/images/banner.png` is typeset by showcase.py around this icon. The screenshots `_image/editor.png` and `_image/github-pages.png` are browser captures of the real pages, with sample headlines in the report. They are not generated images.
