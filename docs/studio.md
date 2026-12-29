# Brainbox Studio

For EEG, see [Brainbox EEG](eeg.md).

Records, reviews, scores, and reports sleep studies in the browser, on this computer only.

    uv run --no-project --with-editable . brainbox-studio     # or, once installed: brainbox-studio

**Live EEG** and **Live sleep** find the amplifier and show its signals at once, without patient details. The address
`http://127.0.0.1:8770/?live=eeg` (or `?live=sleep`) does the same as a bookmark. The session is stored while it runs;
when you stop it, you keep it, with a name if you like, or discard it. If the page is closed first, it stays in the list.

Studies are kept in `~/BrainboxStudies` (change with `--folder`), one folder each. They are not encrypted.
A file `report_template.html` in that folder replaces the built-in report; codes such as `{{ahi}}` are listed by
`/files/<study>/<scorer>/codes.json`.

**Not a medical device.** Draft scoring has only been tested on simulated signals.

## Functions compared with the published feature lists

The list comes from the brochures below. It is an independent program: no code, artwork, or file format was copied.

| Function | State |
|---|---|
| Patient details, study list, search | yes |
| Recording with reconnection, review and scoring while recording | yes (Compumedics Grael only) |
| Electrode check before recording, stored with the study | yes (accuracy not verified) |
| Biocalibration markers, observation form at intervals, manual position / snoring / pressure | yes |
| Warnings for SpO2 and pulse | yes (convenience only) |
| Several panes with their own time window, drag-and-drop traces, four workspaces | yes |
| ECG artifact removal, chest + belly sum, phase angle, breathing rate | yes |
| Flow-volume and chest-belly loops | yes (without units) |
| Stages, events, CAP phase A, REM without atonia markers | yes, by hand |
| Draft scoring of stages, breathing, desaturations, arousals, limb movements | yes, unvalidated |
| Hypopnea rules: 3 % or arousal, 4 %, laboratory | yes |
| Results while scoring, comparison of scorers, split-night criteria | yes |
| Report with own template, position / REM / pressure breakdown, hypoxic burden | yes (burden simplified) |
| EDF+ import and export, CSV, log of changes | yes |
| Video and audio | no |
| Control or readout of CPAP / bi-level / ASV devices | no, pressure is typed in |
| MSLT naps, combining several studies in a report | no |
| CAP statistics, esophageal pressure analysis, ECG arrhythmia / ST / HRV | no |
| Word reports, laboratory management, user accounts, electronic signature | no |
| Native study files of other vendors | no, use EDF |

Sources: Compumedics [recording](https://www.compumedics.com.au/wp-content/uploads/2016/08/AG348-01-ProFusion-SLEEP4-recording-flyer-LR2.pdf)
and [scoring](https://www.compumedics.com.au/wp-content/uploads/2016/08/AG478-01-ProSLEEP4-scoring-flyer-LR.pdf)
flyers and [product page](https://www.compumedics.com.au/en/?p=485); [EDF+ specification](https://www.edfplus.info/specs/edfplus.html).

## Checking the leads

**Check leads** on the first page starts a live session and shows a diagram of the head and body with the contact of
each lead, updated twice a second. During any recording the same diagram is in the **Leads** tab of both views.

| Mark | Meaning |
|---|---|
| ✓ | below 10 kΩ |
| ! | 10 to 200 kΩ: poor contact |
| ✗ | above 200 kΩ: not connected (an open input of a Grael reads about 315 kΩ) |

The amplifier sends its test tone (1 µA, 16 Hz) through the leads meanwhile. The tone swamps the signals, so the leads
are stored as missing until two seconds after the check; belts, SpO2, and the other sensors go on. The tone ends when
the check is stopped, when the recording ends, or 8 seconds after the page was closed. The last result is kept with the
study. Reference and ground cannot be measured, but without them every lead reads as not connected. The values have not
been compared with known resistors.
