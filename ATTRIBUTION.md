# Attribution

What TARS and its training data are built from, and under which terms. The code is MIT (`LICENSE`); the trained
wake models are CC BY-NC-SA 4.0 (`models/LICENSE.md`), because of the non-commercial sources below.

"How it's used" says whether a thing is **in this repo**, **hosted** in the training dataset on Hugging Face (the
clips and features `training/` makes, never anyone's own recordings), or only **downloaded** from its source by a
script.

## Models TARS runs

| Model | License | How it's used |
|---|---|---|
| [microWakeWord](https://github.com/kahrendt/microWakeWord) (the model architecture and training code) | Apache 2.0 | trains the wake model; the trained "hey TARS" model is in this repo |
| [Vosk small-en-us 0.15](https://alphacephei.com/vosk/models) | Apache 2.0 | the wake double-check; downloaded on first use |
| [Silero VAD](https://github.com/snakers4/silero-vad) | MIT | speech detection; downloaded |
| [Smart Turn](https://github.com/pipecat-ai/smart-turn) | BSD 2-Clause | end of turn; downloaded |
| [WeSpeaker ResNet34-LM](https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM) | CC BY 4.0 | speaker ID; downloaded |
| [WeSep](https://github.com/wenet-e2e/wesep) (BSRNN + ECAPA, pretrained on VoxCeleb) and [WeSpeaker](https://github.com/wenet-e2e/wespeaker) | Apache 2.0 | `[extract]`'s server, an enrolled voice taken out of the TV; installed apart, never in this repo |
| [openWakeWord](https://github.com/dscripka/openWakeWord) (library; its pretrained models are CC BY-NC-SA 4.0) | Apache 2.0 | only for pretrained names like "hey_jarvis" |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) and [CTranslate2](https://github.com/OpenNMT/CTranslate2), with [Whisper](https://github.com/openai/whisper)'s English models | MIT | speech to text at home (`[stt] provider = "local"`); the optional extra `local`, the model downloaded on first use |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), with its int8 exports of NVIDIA's [Parakeet TDT 0.6B v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) and [Parakeet TDT-CTC 110M](https://huggingface.co/nvidia/parakeet-tdt_ctc-110m) | Apache-2.0; the models CC-BY-4.0 (NVIDIA) | speech to text at home (`[stt] local_model = "parakeet-110m"` or `"parakeet-0.6b"`); the optional extra `local`, the model downloaded from sherpa-onnx's releases on first use, never in this repo |
| [Piper](https://github.com/OHF-Voice/piper1-gpl) (`piper-tts`, with espeak-ng) | GPL-3.0 | the voice at home (`[tts] provider = "piper"`); the optional extra `local`, never in this repo. TARS's own code stays MIT; an install with Piper in it is also under Piper's GPL-3.0 |
| [Piper's voice joe (medium)](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/joe/medium) | CC0 (its dataset, and the rdh voice it was fine-tuned from) | the default voice at home (`[tts] piper_voice`); downloaded on first use. Another voice is under its own model card's terms |
| [mlx-audio](https://github.com/Blaizzy/mlx-audio), with [Kokoro 82M](https://huggingface.co/hexgrad/Kokoro-82M) and Parakeet | MIT; Kokoro Apache-2.0 | a speech server on a Mac that TARS can hear and speak through (`[stt] local_url`, `[tts] provider = "local"`); installed apart, never in this repo |

## Data TARS looks up

| Data | License | How it's used |
|---|---|---|
| [OpenStreetMap](https://www.openstreetmap.org/copyright) © OpenStreetMap contributors, through [Nominatim](https://nominatim.org) | ODbL 1.0 | a phone's nearest street address, asked for when a device tracker has `address = "openstreetmap"`; said as OpenStreetMap's |

## Web UI

| Asset | License | How it's used |
|---|---|---|
| [Newsreader](https://github.com/productiontype/Newsreader) and [Instrument Sans](https://github.com/Instrument/instrument-sans) | SIL OFL 1.1 (`webui/src/fonts/OFL.txt`) | the web UI's and the site's fonts, in this repo |

## The LED panel's fonts

TARS writes on the LED panel (`display_text.py`) with bitmaps of these fonts' letters, digits and punctuation
(`src/voice_assistant/display_fonts.json`, made by `tools/display_fonts.py`); the fonts themselves aren't in this
repo. The bitmaps are a modified version of the fonts, under the fonts' own license (its text and their notices are in
`src/voice_assistant/display_fonts.LICENSES.md`), and each goes by its look instead of its name, as the license can
keep the original name for the unmodified font.

| Font | Author | License | TARS's name |
|---|---|---|---|
| [Press Start 2P](https://fonts.google.com/specimen/Press+Start+2P) | CodeMan38 | SIL OFL 1.1 | arcade |
| [Silkscreen](https://fonts.google.com/specimen/Silkscreen) | Jason Kottke | SIL OFL 1.1 | caps |
| [Jersey 10](https://fonts.google.com/specimen/Jersey+10), [15](https://fonts.google.com/specimen/Jersey+15) and [20](https://fonts.google.com/specimen/Jersey+20) | Sarah Cadigan-Fried | SIL OFL 1.1 | bold |
| [Tiny5](https://fonts.google.com/specimen/Tiny5) | Stefan Schmidt | SIL OFL 1.1 | round |
| [Jacquard 12](https://fonts.google.com/specimen/Jacquard+12) | Sarah Cadigan-Fried | SIL OFL 1.1 | blackletter |
| [Jacquarda Bastarda 9](https://fonts.google.com/specimen/Jacquarda+Bastarda+9) | Sarah Cadigan-Fried | SIL OFL 1.1 | gothic script |
| [Micro 5](https://fonts.google.com/specimen/Micro+5) | Sarah Cadigan-Fried | SIL OFL 1.1 | compact |
| [Monocraft](https://github.com/IdreesInc/Monocraft) | Idrees Hassan | SIL OFL 1.1 | game |
| [Ark Pixel](https://github.com/TakWolf/ark-pixel-font) (10 and 12 px, its Latin letters) | TakWolf | SIL OFL 1.1 | clean |

## The Atom's firmware

| Part | License | How it's used |
|---|---|---|
| [ESPHome](https://esphome.io) | C++ MIT, Python GPLv3 | builds the firmware; `firmware/components/micro_wake_word` is its wake word component with one small change, under its own terms (GPLv3 for its `__init__.py`) |
| [M5Stack's ESPHome configuration](https://github.com/m5stack/esphome-yaml) | MIT | the Atom's pins and audio settings, in `firmware/atom-voices3r/tars-atom.yaml` |
| [esphome-audio-stack](https://github.com/n-IA-hane/esphome-audio-stack) | MIT | the audio chip and echo canceller; downloaded at build |
| [Monocypher](https://monocypher.org) 4.0.2 | BSD 2-Clause or CC0 | the device key's Ed25519 signature; in this repo (`firmware/components/tars_body/monocypher*`) |
| [esp_websocket_client](https://components.espressif.com/components/espressif/esp_websocket_client) | Apache 2.0 | the connection to the brain; downloaded at build |

## Voices the training clips were synthesized with

| Source | License | How it's used |
|---|---|---|
| [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) | Apache 2.0 | clips hosted (permissive set) |
| OpenAI text-to-speech | output owned by the maker; AI-generated, and disclosed as such | training clips and the held-out test voices hosted (permissive set); `tools/demo_audio/` in this repo |
| [Piper](https://github.com/rhasspy/piper) voices ([model cards](https://huggingface.co/rhasspy/piper-voices)) | per voice | clips hosted, split by the voice's terms: |
| ... trained from scratch: libritts-high (CC BY 4.0), cori, kristin (public domain), john (from kristin) | as listed | permissive set |
| ... fine-tuned from lessac ([Blizzard 2013 license](https://www.cstr.ed.ac.uk/projects/blizzard/2013/lessac_blizzard2013/license.html), research only), including libritts_r (the Piper LibriTTS clips), vctk, arctic, jenny_dioco and others; ryan (CC BY-NC-SA) and the voices built on it; l2arctic, semaine, hfc (NC datasets) | non-commercial | non-commercial set (CC BY-NC-SA 4.0) |
| ... alan (all rights reserved), and amy, danny, kusal (no license found) | none usable | not used: no clip from them, or derived from them, is in the models or the hosted sets |
| ... non-English voices, for the double-check's accented clips | per voice | used locally for stage 2, never hosted; left out for no usable license or a source built on one above: ar_JO-kareem, zh_CN-huayan, sv_SE-lisa, eu_ES-antton, eu_ES-maider (from amy), ka_GE-natia, ru_RU-irina, es_MX-claude |
| [piper-sample-generator](https://github.com/rhasspy/piper-sample-generator) | MIT | generates the Piper LibriTTS clips |
| [Chatterbox Turbo](https://github.com/resemble-ai/chatterbox) | MIT | clones Common Voice speakers: test clips, and the large pair's training clips; never hosted |

## Speech, noise and rooms

| Source | License | How it's used |
|---|---|---|
| [Mozilla Common Voice](https://commonvoice.mozilla.org/) (via the Mozilla Data Collective) | CC0 | downloaded; the speakers cloned for testing and for the large pair |
| [LibriSpeech](https://www.openslr.org/12/) | CC BY 4.0 (read from LibriVox, public domain) | downloaded; lookalike words cut from it are hosted |
| [LibriTTS-R](https://www.openslr.org/141/) | CC BY 4.0 | the base of Piper's libritts_r voice |
| [VCTK 0.92](https://datashare.ed.ac.uk/handle/10283/3443) | CC BY 4.0 | downloaded; voice conversions into its speakers are made locally and never hosted |
| [MUSAN](https://www.openslr.org/17/) | CC BY 4.0 overall; some music tracks CC BY-SA or CC BY-ND (see its LICENSE files) | downloaded; training background noise |
| [RIRS_NOISES](https://www.openslr.org/28/) | Apache 2.0 | downloaded; room echoes |
| [MIT IR Survey](https://mcdermottlab.mit.edu/Reverb/IR_Survey.html) | not stated | downloaded; room echoes |
| [AudioSet](https://research.google.com/audioset/) (the [agkphysics](https://huggingface.co/datasets/agkphysics/AudioSet) copy) | dataset CC BY 4.0; the audio is from YouTube | downloaded; background noise |
| [FMA](https://github.com/mdeff/fma) (fma_small, fma_xsmall) | per track, chosen by the artist, many NC or ND | downloaded; background music |
| [ESC-50](https://github.com/karolpiczak/ESC-50) | CC BY-NC 3.0 | downloaded; test noise |
| [microWakeWord's negative features](https://huggingface.co/datasets/kahrendt/microwakeword) | CC BY-NC 4.0 | downloaded; the wake model's negatives |
| [kNN-VC](https://github.com/bshall/knn-vc) | MIT | voice conversion, run locally |
| [MMS forced aligner](https://docs.pytorch.org/audio/main/generated/torchaudio.pipelines.MMS_FA.html) | CC BY-NC 4.0 (weights) | finds the lookalike words in LibriSpeech |

Nothing a household records (its wakes, requests and voiceprints) is ever committed or hosted.
