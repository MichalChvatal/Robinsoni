# Fix `low_snr` for cropped T2W images

## Objective

Correct the false low-SNR results for **T2W coronal orthogonal plane** and retain the axial zero-score regression fix. Start from the current working tree. It already contains the axial fallback and associated tests.

## Reproduce

Use `data/DICOMDIR_MR50000_ukazka_jednoho_mereni.zip` with `config/protocols/prostate_pirads_v2_1.yaml`. Inspect the acquisition and individual image results for `image:low_snr`. Run on fresh test storage so the worker evaluates the DICOM pixels again.

| DICOM SeriesDescription | Slices | Observed with the axial fix |
| --- | ---: | --- |
| `t2_tse_tra` | 26 | Median 27.48. All slices score between 24.13 and 32.58. The original median was 0.00. |
| `t2_tse_cor` | 24 | Median 20.41. The foreground fallback runs on 14 slices. DICOM InstanceNumber 13–22 still use the corner method and score 3.42–5.54. |

The coronal series can be flagged red despite its median. The PI-RADS role `t2w_coronal` misses the existing `t2w_cor` threshold entry, so the warning cutoff defaults to 5.0. Nine slices are below it, exceeding the detector's bulk-red rule of more than one third of measured slices. Running the current foreground estimator directly on instances 13–22 yields 22.16–24.62. These values are debugging references.

## Implementation

1. In `backend/mr_quality_monitor/analysis/image_quality/detectors.py`, inspect `LowSNRDetector.detect`, `_corner_stats`, and `_foreground_snr`. The present gate accepts pooled corner statistics whenever `corner_mean + 3 × corner_std` falls below the foreground upper decile. A cropped slice can pass that gate while the corners still contain tissue. The cutoff can help select foreground after the background estimate has been validated.
2. Validate corner background independently. Evaluate corner regions separately so anatomy and air in different corners cannot inflate a pooled standard deviation. A practical starting point is to examine small contiguous patches within each corner, requiring a sufficient sample count, low intensity relative to representative foreground, and measurable variation. Reject constant padding and patches where the apparent variation is driven by an anatomy boundary or a padding transition. Compare candidate and rejected patches on the coronal instances above and on a slice with clean air corners. Pool only compatible accepted background samples, or use a representative accepted patch, and document the criteria you choose.
3. Reuse the native-neighbor foreground estimator when no reliable corner background remains. Preserve its minimum pair count and the `GRAY` / `snr_unavailable` outcome when a usable estimate cannot be computed. Keep acquisition and per-image results consistent, including affected slice indices when an unmeasurable slice precedes a measured one. Treat the foreground result as a single-image quality estimate.
4. Resolve the PI-RADS roles to their existing threshold entries in `config/image_quality.yaml` or in a focused SNR role lookup. Verify these pairs: `t2w_coronal → t2w_cor`, `t2w_axial → t2w_tra`, and `t2w_sagittal → t2w_sag`. Preserve legacy roles, custom explicit role overrides, and the default for unknown roles. The T2W entries currently use OK 5.0 and warning 3.0. Fix the estimator independently of the role mapping.

## Verification

- Add a focused regression for contaminated corners where the old upper-decile gate still accepts the corner statistics. Also exercise clean noisy background, an unmeasurable constant or padded slice, and genuinely noisy input. Assert estimator behavior as well as the configured role thresholds.
- Extend the archive checks in `tests/test_reference_measurements.py`. Exercise the actual PI-RADS roles and verify the score for each of the 24 coronal slices, especially instances 13–22, plus the acquisition result and applied thresholds. Assert that the false red flag disappears and the 26 axial slice scores remain finite and positive. Use the measured values above as references when inspecting results. Exact scores may change with the selected estimator.
- Run the reference and validation tests. On Windows, give pytest a new writable `--basetemp` under `.tmp`. Worker CLI tests with a temporary app config must set `image_quality_path` to the repository threshold file. Include the per-image GUI regression in `tests/test_gui.py`.
- Report the before and after score ranges, the number of slices using each estimator, and the tests run. Previously stored findings require fresh analysis to show new scores.
