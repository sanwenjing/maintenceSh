/*
 * mod_bcg729.c -- FreeSWITCH 的 G.729 编解码模块（基于 bcg729）
 *
 * 为什么存在：FreeSWITCH 上游（release 与 master）只带 mod_g729 的透传实现，
 * 服务端一旦要参与媒体（放音、会议、语音信箱、IVR）就转不了码。这里照
 * src/mod/codecs/mod_g729/mod_g729.c 的骨架写一个薄封装，编解码调用
 * Belledonne 的 bcg729（LGPL）。
 *
 * 帧格式：G.729 = 8kHz / 80 samples / 20ms / 10 bytes
 */

#include "switch.h"
#include <string.h>
#include <bcg729/encoder.h>
#include <bcg729/decoder.h>

SWITCH_MODULE_LOAD_FUNCTION(mod_bcg729_load);
SWITCH_MODULE_DEFINITION(mod_bcg729, mod_bcg729_load, NULL, NULL);

struct bcg729_context {
	bcg729EncoderChannelContextStruct *enc;
	bcg729DecoderChannelContextStruct *dec;
};

static switch_status_t switch_bcg729_init(switch_codec_t *codec, switch_codec_flag_t flags, const switch_codec_settings_t *codec_settings)
{
	struct bcg729_context *context = NULL;
	int encoding, decoding;

	encoding = (flags & SWITCH_CODEC_FLAG_ENCODE);
	decoding = (flags & SWITCH_CODEC_FLAG_DECODE);

	if (!(encoding || decoding) || (!(context = switch_core_alloc(codec->memory_pool, sizeof(struct bcg729_context))))) {
		return SWITCH_STATUS_FALSE;
	}
	memset(context, 0, sizeof(struct bcg729_context));

	if (codec->fmtp_in) {
		codec->fmtp_out = switch_core_strdup(codec->memory_pool, codec->fmtp_in);
	}

	if (encoding) {
		context->enc = initBcg729EncoderChannel((uint8_t)0);
	}
	if (decoding) {
		context->dec = initBcg729DecoderChannel();
	}

	if ((encoding && !context->enc) || (decoding && !context->dec)) {
		switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_ERROR, "bcg729 channel init failed\n");
		return SWITCH_STATUS_FALSE;
	}

	codec->private_info = context;

	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t switch_bcg729_destroy(switch_codec_t *codec)
{
	struct bcg729_context *context = codec->private_info;

	if (context) {
		if (context->enc) {
			closeBcg729EncoderChannel(context->enc);
			context->enc = NULL;
		}
		if (context->dec) {
			closeBcg729DecoderChannel(context->dec);
			context->dec = NULL;
		}
	}
	codec->private_info = NULL;

	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t switch_bcg729_encode(switch_codec_t *codec,
											switch_codec_t *other_codec,
											void *decoded_data,
											uint32_t decoded_data_len,
											uint32_t decoded_rate, void *encoded_data, uint32_t *encoded_data_len, uint32_t *encoded_rate,
											unsigned int *flag)
{
	struct bcg729_context *context = codec->private_info;

	if (!context || !context->enc) {
		return SWITCH_STATUS_FALSE;
	}

	if (decoded_data_len % 160 == 0) {
		uint32_t new_len = 0;
		int16_t *ddp = (int16_t *) decoded_data;
		uint8_t *edp = (uint8_t *) encoded_data;
		int loops = (int) decoded_data_len / 160;
		int x;

		for (x = 0; x < loops && (new_len + 10) <= *encoded_data_len; x++) {
			uint8_t blen = 0;
			bcg729Encoder(context->enc, ddp, edp, &blen);
			ddp += 80;
			edp += 10;
			new_len += 10;
		}

		if (new_len <= *encoded_data_len) {
			*encoded_data_len = new_len;
		} else {
			switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_ERROR, "buffer overflow!!! %u >= %u\n", new_len, *encoded_data_len);
			return SWITCH_STATUS_FALSE;
		}
	}

	return SWITCH_STATUS_SUCCESS;
}

static switch_status_t switch_bcg729_decode(switch_codec_t *codec,
											switch_codec_t *other_codec,
											void *encoded_data,
											uint32_t encoded_data_len,
											uint32_t encoded_rate, void *decoded_data, uint32_t *decoded_data_len, uint32_t *decoded_rate,
											unsigned int *flag)
{
	struct bcg729_context *context = codec->private_info;

	if (!context || !context->dec) {
		return SWITCH_STATUS_FALSE;
	}

	if (encoded_data_len % 10 != 0) {
		switch_log_printf(SWITCH_CHANNEL_LOG, SWITCH_LOG_ERROR, "frame is an odd size [%u]\n", encoded_data_len);
		return SWITCH_STATUS_BREAK;
	}

	{
		uint32_t new_len = 0;
		uint8_t *bdp = (uint8_t *) encoded_data;
		int16_t *ddp = (int16_t *) decoded_data;
		int loops = (int) encoded_data_len / 10;
		int x;

		for (x = 0; x < loops && (new_len + 160) <= *decoded_data_len; x++) {
			bcg729Decoder(context->dec, bdp, 0, 0, 0, 10, ddp);
			bdp += 10;
			ddp += 80;
			new_len += 160;
		}
		*decoded_data_len = new_len;
	}

	return SWITCH_STATUS_SUCCESS;
}

SWITCH_MODULE_LOAD_FUNCTION(mod_bcg729_load)
{
	switch_codec_interface_t *codec_interface;
	int mpf = 10000, spf = 80, bpf = 160, ebpf = 10, count;

	*module_interface = switch_loadable_module_create_module_interface(pool, modname);

	SWITCH_ADD_CODEC(codec_interface, "G.729");
	for (count = 12; count > 0; count--) {
		switch_core_codec_add_implementation(pool, codec_interface,
											 SWITCH_CODEC_TYPE_AUDIO, 18, "G729", NULL, 8000, 8000, 8000,
											 mpf * count, spf * count, bpf * count, ebpf * count, 1, count * 10,
											 switch_bcg729_init, switch_bcg729_encode, switch_bcg729_decode, switch_bcg729_destroy);
	}

	return SWITCH_STATUS_SUCCESS;
}

/* For Emacs:
 * Local Variables:
 * mode:c
 * indent-tabs-mode:t
 * tab-width:4
 * c-basic-offset:4
 * End:
 */
