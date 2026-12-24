# validator-catalog

One brainlife.io validator for every datatype that has no dedicated one.

When someone uploads data to brainlife.io (web upload or `bl data upload`), brainlife runs the
datatype's *validator* before the data is archived. A validator checks the uploaded files, links
them into `output/` for the archiver, and reports errors (which stop the upload) and warnings
(which are shown but let it through). Until now 116 of 140 datatypes had no validator, so their
uploads were archived unchecked and could not be made through the web UI.

This App validates any datatype from its list of files, taken from the brainlife.io datatype
catalog (maintained by the brainlife.io team). Datatypes that
already have a dedicated validator (for example `brainlife/validator-neuro-anat`) keep it.

## What it checks

| Check | Result if it fails |
|---|---|
| A required file or directory was not uploaded | error |
| A required role is missing from an App output | warning (see below) |
| An App output has no data for its datatype, including one with all-optional fields | error |
| An App declared an output folder that is not in its task | error |
| A file is empty | error |
| A gzip file is truncated or corrupt (`.nii.gz`, `.mgz`, `.gz`) | error |
| A NIfTI file has no valid NIfTI-1 or NIfTI-2 header | error |
| A JSON file does not parse | error |
| bvals/bvecs contain something other than numbers | error |
| A file's leading bytes do not match its format: MGH/MGZ, PNG, JPEG, PDF, HDF5, ZIP/TRX, MAT/EEGLAB, EDF, BDF, FIF, BrainVision header, MRtrix `.tck`, TrackVis `.trk` | error |
| A TSV/CSV has no header row or uneven columns | warning |
| bvecs is not 3 rows; bvals and bvecs counts differ; bvals differ from the DWI volume count | warning |
| SVG, HTML or GIfTI text markers are missing | warning |
| A directory is empty; a Zarr directory has no `zarr.json`, `.zgroup` or `.zarray` | warning |
| An App wrote files its datatype does not list (they are kept in the dataset) | warning |

For **App outputs**, every check above that compares the files with the catalog (missing roles, wrong
layout, unreadable or wrong-format files) is a **warning**, not an error. Warehouse archives nothing
when a validator reports an error, while the task itself still shows as finished, so an error would
silently drop the App's dataset. Before this validator, App outputs of these datatypes were archived
as written; they still are, and the warning tells the App developer what to fix. These problems still
stop an App output: it has no data at all, its declared output folder is missing, its folder cannot be
read, its files cannot be published to `output/`, or an AWS Batch runner did not confirm staging the
complete output folder. When one of these stops it, the catalog mismatches are listed as errors too,
since nothing is archived. Direct uploads keep every error above.

Only what is published counts as data. For older Apps that map each file from the task folder, a
configured path that does not exist is skipped (no broken link), and a log or other file beside the
mapped paths does not count. In a dedicated output folder whose layout does not match the catalog,
any non-empty file the App wrote counts, so loose tract bundles are still archived.

The format of each file comes from its name in the catalog (`dwi.nii.gz` is NIfTI, `channels.tsv`
is TSV, and so on). Files with unknown extensions are only checked for being present and not empty.

### App output folders

For an App with a dedicated output folder, the validator preserves the source names and subdirectories
beside the datatype's canonical files. A single warning summarizes additional entries. Direct uploads
and older Apps without a dedicated output folder continue to use only the configured file mappings.

- A `generic/image/png` App with no `image.png` can supply one other root-level PNG. Its PNG chunks,
  checksums and image dimensions are checked before it is exposed as `image.png`. Multiple candidates
  require the App to identify its image by the canonical name.
- A `report/html` App can supply one root-level HTML document when `index.html` is absent.
  It becomes `index.html` and retains its original filename; relative links continue to resolve beside
  it. A root report identified by an HTML document marker can be self-contained or use loose assets,
  so a separate `html/` directory is optional for this layout. Existing nested reports stay in `html/`
  with their original asset paths. An assets-only folder without a report gets a warning.
- A `neuro/tcks` App that wrote its bundles only as loose `.tck` files at the output root, with no
  `tcks/` folder and no `tcks.json`, gets the standard layout rebuilt from them: each file is
  published as `tcks/<name>.tck`, and `tcks.json` is generated as a list of
  `{"name": "<name>", "filename": "<name>.tck", "nfibers": <count>}`, the format
  app-optic-radiation-track writes. `nfibers` is the `count:` line of the MRtrix header (the text
  before `END`), or `null` when the header has none. The loose originals are kept too. A warning
  says the layout was rebuilt so the App developer still fixes the App. Nothing is rebuilt when the
  App also wrote a `tcks/` folder or a `tcks.json`, or when any loose `.tck` lacks an MRtrix header;
  those outputs are archived as written, as below. On symlink runners the `tcks/` files are hard
  links (a symlink if that fails), so a dependent App can `cp -R` the folder.
- Other loose image or tract files do not replace a collection's manifest and data folder, and a
  parcellation image still needs its label mapping. `generic/images` is not rebuilt because its
  `images.json` format is not documented. An App output missing these is archived as written, with
  a warning naming each missing component.

Batch runners that explicitly set `_catalog_batch.materialize_output` to `true` receive regular
output files and directories, including companion assets and canonical aliases. This supports S3
uploads that skip symlinks. Other runners keep files as symlinks; folders become real folders of
hard links (no extra disk space), so a dependent task in the same process can copy one with
`cp -R "$input" ./name/` (GNU `cp -R` copies a symlinked folder as a link and fails). If hard links
are not possible (another filesystem, or links not permitted) the folder stays a symlink. Each run replaces the validator's
output tree, leaving the producer files intact. For an App output folder, the Batch scheduler sends its
producer ID and subdirectory and the runner confirms full staging before invoking the validator.
A marked job with a missing or mismatched descriptor or staging confirmation fails explicitly.
Deploy the corresponding scheduler and runner support together before enabling this Batch path.

Unexpected exceptions in individual format checks are recorded as warnings. A failure to stage or
publish a required output prevents successful archiving.

Metadata, tags and datatype tags given at upload are passed through unchanged. If the validator
would write a numeric `NaN`, `Infinity` or `-Infinity` to `product.json`, it fails before replacing
the output directory or product. Text such as `"NaN"` is valid and stays intact.

## How it runs on brainlife.io

- `main` runs `validate.py` in `docker://python:3.12-slim`. It uses only the Python standard
  library.
- `config.json` (written by brainlife's `finalize-upload`) maps each file id to its uploaded path;
  `_outputs[0].datatype` says which datatype was uploaded.
- `rules.json` lists every datatype's files (`id`, `filename` or `dirname`, `required`). It is
  generated from the catalog, never edited by hand:

  ```
  cd datatype-catalog
  python tools/bldt.py validator-rules ../validator-catalog/rules.json
  ```

- `dirname: "."` (`raw`, `neuro/dtiinit`) means the datatype is the whole upload directory: each
  entry in it is linked into `output/`.

- A datatype uses this validator when its record on brainlife.io has
  `validator: brainlife/validator-catalog` and `validator_branch: main`. The catalog tool attaches
  it only to datatypes with no validator, and writes an undo log:

  ```
  python tools/bldt.py set-validator --dry-run          # list what would change
  python tools/bldt.py set-validator --only neuro/pet   # one datatype
  python tools/bldt.py undo docs/backfill/datatypes/<stamp>-validator-undo.json
  ```

## Run it locally

```
cd <a directory with config.json and the uploaded files>
python /path/to/validator-catalog/validate.py
cat product.json
```

## Tests

```
pip install pytest nibabel numpy Pillow
pytest -q tests
```

## Design

Kept with the brainlife.io datatype catalog (`docs/superpowers/specs/2026-11-25-catalog-validator-design.md`).

## Image previews

After successful validation, the validator checks for a `secondary` path in its task
directory. If the path is absent, it writes `"secondary": false` in `product.json`
so Warehouse can skip the extra archive task. Existing paths and inconclusive
checks leave the decision to Warehouse.

For catalog-declared NIfTI, MGH and MGZ images, the validator embeds a labeled PNG
of three native voxel slices in `product.json`'s `brainlife` array. The preview
reorders and flips the voxel axes to their nearest anatomical directions and
preserves the pixel aspect ratio. Each view uses the slice with the most finite,
nonzero voxels, with ties resolved toward the center. Four-dimensional images
use their first volume. Grayscale is scaled to the displayed slices; parcellation
label colors are illustrative and may repeat. PNG and JPEG inputs receive
thumbnails. A 16- or 32-bit grayscale PNG is scaled from its 1st to its 99th
percentile to 0-255 for the thumbnail, so high values do not clip to white. A
JPEG holding several pictures (MPO, written by many phones and cameras) uses its
first picture. For `generic/image/png` and `generic/images`, previews can also use
alternate image names in the primary output and files directly under `images/`.

At most three files get a preview, in catalog order then filename order. Each PNG
is at most 64 KiB. The renderer omits previews as necessary to keep the complete
product below Amaretti's 1 MiB limit. It skips oversized inputs (32 million voxels
per first volume, 2,048 voxels per axis, or 16 million raster pixels), unsupported
image types and unreadable images, and reports a warning. Existing validation
errors, tags, metadata, product items and primary files are preserved.

The optional rendering phase runs with NumPy, NiBabel and Pillow from the pinned
Brainlife DIPY 1.1.1 image. To run it after validation locally, install those
packages and run `python /path/to/validator-catalog/preview.py --rules /path/to/validator-catalog/rules.json`
in the task directory.
