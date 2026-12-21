# Portrait photos: provenance (TKT-59)

**Status: origin and licence unproven. Waiting on the owner. Not cleared for a public or open-source build.**

The board works without these files. With no portrait for a name, the UI draws the generated SVG face
(README, "Faces"). To run or ship without them, set `LESTO_FACES_DIR=off`, point it at an empty folder,
or leave these JPGs out of the package. `LESTO_FACES_DIR=<folder>` also lets an owner keep private
portraits outside the repo. Relative paths start at the DB's folder, so `faces` in `data/config.env`
means `data/faces/`. A name needs both `<name>.jpg` and `<name>-bust.jpg` to count.

## What the repo shows

| Evidence | Finding |
|---|---|
| Commit `25aa0e5` (2026-11-08, the project maintainer) | Adds 30 files (15 names). The message says: "the 14 agents from **Gemini portraits** plus the owner, Greg". |
| Commit `60c2204` (2026-11-08, the project maintainer) | Adds `claude.jpg` and `claude-bust.jpg`: "The owner's chosen photo replaces the robot face wherever 'claude' is the author". No source is given. |
| History | No other commits touch `static/faces/`. No renames (`git log --follow`). |
| File format | Baseline JPEG, 192x192 (`<name>.jpg`) and 384x384 (`<name>-bust.jpg`). |
| Metadata, 14 agents + claude | Stripped. JFIF at 300 dpi, a minimal EXIF IFD (resolution and unit only), and an empty Photoshop APP13 block on the bust files. That pattern points to a re-export by an image editor. No XMP, IPTC, C2PA/JUMBF, creator, copyright, software or "AI generated" marker. |
| Metadata, greg | A different pipeline: JFIF at 72 dpi with an EXIF orientation tag. No creator, copyright or source either. |
| Checks | Done locally on the bytes only (JPEG segment and EXIF parsing). No image was uploaded or looked up anywhere. |

The metadata can't confirm or rule out "Gemini". If Gemini made them, Google's SynthID watermark is
invisible and can't be checked from the repo.

## Per file

| Files | Who | Source (as recorded) | Author / tool | Licence | Added |
|---|---|---|---|---|---|
| `albert`, `ben`, `daniel`, `david`, `hugo`, `jennifer`, `lena`, `marcus`, `maya`, `paula`, `priya`, `quinn`, `sofia`, `viktor` (`.jpg` + `-bust.jpg`, 28 files) | Imaginary agent personas | Commit message: "Gemini portraits" | Probably Google Gemini image generation, per the commit message only. Not provable from the files. | **Unknown.** Depends on the Gemini terms the owner accepted and on the prompts and inputs used. | 2026-11-08, `25aa0e5` |
| `greg.jpg`, `greg-bust.jpg` | The owner, a real person | Not recorded | Unknown (photo or generated?) | **Unknown.** A real person's likeness also needs their consent to publish. | 2026-11-08, `25aa0e5` |
| `claude.jpg`, `claude-bust.jpg` | Stands in for the `claude` actor | "The owner's chosen photo" | Unknown | **Unknown** | 2026-11-08, `60c2204` |

## The "claude" portrait

"Claude" is Anthropic's product name and trademark. A face shipped under that name could suggest that
Anthropic endorses Lesto or that this is Claude's likeness. Recommendation: **drop `claude.jpg` and
`claude-bust.jpg` from any public build** and keep the generated robot face for the `claude` actor (this is
what happens automatically when the files are absent). The owner can keep them in a private
`LESTO_FACES_DIR` for the live board.

## Open questions for the owner (TKT-59)

1. Where did each set come from (tool, account, date, prompts or source photos)?
2. Under what licence or terms can they be redistributed (Apache-2.0 compatible, ADR-0007)?
3. Should they stay in the public repo, move to a private `LESTO_FACES_DIR`, or be replaced?

Until these are answered, treat all 32 files as **not redistributable**.

## Owner decision (2026-11-11)

- No portrait photos ship with Lesto. The 32 JPGs were removed from the repository; public builds use the
  generated faces. (They remain in git history until the public repository is cut with clean history, TKT-49/81.)
- The owner's live board keeps them privately in `data/faces/` with `LESTO_FACES_DIR=faces` in `data/config.env`.
- The `claude` portrait is never part of a public build.
- New portraits for public use, if wanted, will be original art the project owns (graphic-designer).
