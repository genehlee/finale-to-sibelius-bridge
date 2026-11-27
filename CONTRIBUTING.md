# Contributing to Finale2Sibelius

Thank you for helping improve `.musx` to Sibelius layout preservation!

## How to Submit `.musx` Edge Cases
Because Finale's internal Enigma XML stores tuplets, custom smart shapes, and expressions using relational pointer IDs, real-world score fixtures are the most valuable contribution you can make:

1. **Minimize & Anonymize:** Strip sensitive composer/copyright metadata or isolate the 2–4 measures demonstrating the layout discrepancy.
2. **Export a Reference PDF:** If you still have access to Finale, include a reference PDF rendered directly from Finale so our `visual_diff.py` harness can measure SSIM layout accuracy.
3. **Open an Issue or PR:** Attach the `.musx` and reference `.pdf` under `tests/fixtures/` with a brief note describing what shifted (e.g., *feathered beam*, *custom hairpin offset*, *locked system break*).
