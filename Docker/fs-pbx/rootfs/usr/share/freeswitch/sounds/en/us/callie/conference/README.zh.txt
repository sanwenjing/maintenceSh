中文会议提示音（espeak-ng 合成，8000Hz 单声道 16bit）。

放在这里而不是 zh/ 下，是因为 mod_conference 的 sound 参数写死了相对路径
conference/conf-xxx.wav，基准是 sound_prefix（= sounds_dir/en/us/callie）。
放这里就不必改 conference.conf.xml 里 8 个 profile 的路径。

注意：如果将来安装官方英文音库包（freeswitch-sounds-en-us-callie），
它会覆盖本目录。要保留中文，装完把这 9 个 wav 再拷回来。
