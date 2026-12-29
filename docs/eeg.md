# Brainbox EEG

Reviews and records EEG in the browser. It is part of [Brainbox Studio](studio.md) and uses the same studies.

    uv run --no-project --with-editable . brainbox-studio

Choose **EEG view** beside a study, or **Add simulated EEG** to try it. To record EEG, choose 512 Hz or more and
"Open in: EEG view". The settings are kept in `eeg_config.json` in the folder of studies. A file
`eeg_report_template.html` there replaces the report; it may use the codes `{{name}}`, `{{id}}`, `{{born}}`, `{{sex}}`,
`{{start}}`, `{{length}}`, `{{rate}}`, `{{kept}}`, `{{history}}`, `{{description}}`, `{{impression}}`,
`{{annotations}}`, and `{{figures}}`.

EEG is drawn with negative voltage upwards, ECG with positive voltage upwards.

**Not a medical device.** The analysis has only been tested on simulated signals. The search for similar waveforms
makes suggestions that a person has to check: on a simulated background, a limit of 80 % found 6 to 8 of 10 sharp
waves in two traces, and 4 to 12 wrong places.

## Functions compared with ProFusion EEG 4.3

The list comes from the online help and release notes on the installation CD of ProFusion EEG 4.3 (build 1076, 2011).
Only this documentation was read. The program was not run or decompiled, and no code, artwork, text, montage file, or
file format was taken from it. The montages here follow the definitions of the 10-20 system. ProFusion is a trademark
of Compumedics Limited, which has nothing to do with this program.

| Function | State |
|---|---|
| Montages: bipolar, average, ears, Cz, Laplacian, weighted derived inputs | yes |
| Montage editor on a head diagram, trace list, own montages | yes |
| Montage sequences with durations | yes |
| Sensitivity in µV/mm, high-pass, low-pass, notch, page length; per page and per trace | yes (µV/mm assumes 96 dpi) |
| Overlay traces, show only some traces, two synchronized or independent views | yes (up to 4 there) |
| Navigation, playing, paging, go to time, event list with filters | yes |
| Annotations: quick list with keys 1-9, regions, single channels, categories, moving by dragging; bookmarks; seizure mark | yes |
| Kept and deleted regions, invert, automatic keep, export of kept regions | yes; nothing is ever erased from the recording |
| Overview of the whole study with spectrogram, events, and regions | yes |
| Maps: voltage, series, frequency bands, slow/fast ratio, coherence | yes, from above only |
| Three-dimensional head | no |
| Search for similar waveforms, oximetry events | yes, suggestions |
| Spectrum of a selection | yes |
| Hyperventilation timer with effort | yes |
| Control of a flash lamp | no, only notes of the frequency |
| Review while recording, following live data | yes |
| Impedance on a head diagram | the check made before the recording |
| Report with texts, phrases, pages, and maps; own template | yes, HTML |
| EDF+ import and export, anonymous export, table of annotations, log of changes | yes |
| Synchronized video and sound, camera control | no |
| Viewing from another computer | no, this computer only |
| Sound or speech alerts, recording before the start, two sampling rates at once, compression | no |
| Automatic spike and seizure detection (a separate product there) | no |
| Cortical stimulator | no, and not planned: it applies current to a patient |
| User accounts, laboratory management, Word reports, native study files | no; use EDF for files |
