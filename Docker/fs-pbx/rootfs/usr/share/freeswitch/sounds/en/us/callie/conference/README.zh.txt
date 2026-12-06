中文提示音（MeloTTS / vits-melo-tts-zh_en 合成，16000Hz 单声道 16bit）。

历史：这批音最初由 espeak-ng 合成（8k，机械感重）。
2026-12-06 起改用 192.168.31.33:9100 的 MeloTTS 重新合成，
存 16k；FreeSWITCH 播放时按通道采样率（8k）自动重采样。

为什么放在这里而不是 zh/ 下：
mod_conference 的 sound 参数写死了相对路径 conference/conf-xxx.wav，
基准是 sound_prefix（= sounds_dir/en/us/callie）。放这里不必改任何 XML。

注意：如果将来安装官方英文音库包（freeswitch-sounds-en-us-callie），
它会覆盖本目录。要保留中文，装完把这些 wav 再拷回来。
