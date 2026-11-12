#include <errno.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavutil/opt.h>
#include "bosc_video_codec.h"

struct BoscVideoCodec {
	AVCodecContext *context;
	AVFrame *frame;
	AVPacket *packet;
	unsigned width;
	unsigned height;
	bool encoder;
	bool first;
	bool drained;
};

BoscVideoCodec *bosc_video_codec_new(unsigned width, unsigned height,
				     bool encoder)
{
	BoscVideoCodec *codec;
	const AVCodec *implementation;
	AVCodecContext *context;

	if (!((width == 320 && height == 240) ||
	      (width == 640 && height == 480))) {
		return NULL;
	}
	implementation = encoder ? avcodec_find_encoder_by_name("libvpx") :
				   avcodec_find_decoder(AV_CODEC_ID_VP8);
	if (!implementation) {
		return NULL;
	}
	codec = calloc(1, sizeof(*codec));
	if (!codec) {
		return NULL;
	}
	codec->width = width;
	codec->height = height;
	codec->encoder = encoder;
	codec->first = true;
	codec->context = avcodec_alloc_context3(implementation);
	codec->frame = av_frame_alloc();
	codec->packet = av_packet_alloc();
	if (!codec->context || !codec->frame || !codec->packet) {
		goto fail;
	}
	context = codec->context;
	context->width = width;
	context->height = height;
	context->max_pixels = (int64_t)width * height;
	context->thread_count = 1;
	context->time_base = (AVRational){ 1, 1000000 };
	context->pkt_timebase = context->time_base;
	context->err_recognition = AV_EF_EXPLODE | AV_EF_CAREFUL;
	if (encoder) {
		context->pix_fmt = AV_PIX_FMT_YUV420P;
		context->framerate = (AVRational){ 30, 1 };
		context->bit_rate = (int64_t)width * height * 30;
		context->gop_size = 64;
		context->qmin = 4;
		context->qmax = 4;
		if (av_opt_set(context->priv_data, "deadline", "good", 0) < 0 ||
		    av_opt_set_int(context->priv_data, "cpu-used", 0, 0) < 0 ||
		    av_opt_set_int(context->priv_data, "lag-in-frames", 0, 0) <
			    0 ||
		    av_opt_set_int(context->priv_data, "auto-alt-ref", 0, 0) <
			    0 ||
		    av_opt_set_int(context->priv_data, "drop-threshold", 0, 0) <
			    0) {
			goto fail;
		}
		codec->frame->width = width;
		codec->frame->height = height;
		codec->frame->format = context->pix_fmt;
		if (av_frame_get_buffer(codec->frame, 32) < 0) {
			goto fail;
		}
	}
	if (avcodec_open2(context, implementation, NULL) < 0) {
		goto fail;
	}
	return codec;
fail:
	bosc_video_codec_free(codec);
	return NULL;
}

void bosc_video_codec_free(BoscVideoCodec *codec)
{
	if (codec) {
		av_packet_free(&codec->packet);
		av_frame_free(&codec->frame);
		avcodec_free_context(&codec->context);
		free(codec);
	}
}

int bosc_video_encode(BoscVideoCodec *codec, const uint8_t *nv12, size_t size,
		      uint64_t timestamp, BoscVideoImage *packet)
{
	unsigned row, column;
	size_t luma;
	int ret;

	if (!codec || !codec->encoder || codec->drained || !nv12 || !packet ||
	    timestamp > INT64_MAX) {
		return -EINVAL;
	}
	*packet = (BoscVideoImage){ 0 };
	luma = (size_t)codec->width * codec->height;
	if (size != luma * 3 / 2 || av_frame_make_writable(codec->frame) < 0) {
		return -EINVAL;
	}
	for (row = 0; row < codec->height; row++) {
		memcpy(codec->frame->data[0] + row * codec->frame->linesize[0],
		       nv12 + row * codec->width, codec->width);
	}
	for (row = 0; row < codec->height / 2; row++) {
		for (column = 0; column < codec->width / 2; column++) {
			codec->frame->data[1][row * codec->frame->linesize[1] +
					      column] =
				nv12[luma + row * codec->width + column * 2];
			codec->frame->data[2][row * codec->frame->linesize[2] +
					      column] =
				nv12[luma + row * codec->width + column * 2 +
				     1];
		}
	}
	codec->frame->pts = timestamp;
	ret = avcodec_send_frame(codec->context, codec->frame);
	if (ret < 0) {
		return -EIO;
	}
	av_packet_unref(codec->packet);
	ret = avcodec_receive_packet(codec->context, codec->packet);
	if (ret < 0 || !codec->packet->size || codec->packet->pts < 0) {
		return -EIO;
	}
	packet->data = malloc(codec->packet->size);
	if (!packet->data) {
		av_packet_unref(codec->packet);
		return -ENOMEM;
	}
	memcpy(packet->data, codec->packet->data, codec->packet->size);
	packet->size = codec->packet->size;
	packet->timestamp = codec->packet->pts;
	av_packet_unref(codec->packet);
	codec->first = false;
	return 0;
}

int bosc_video_decode(BoscVideoCodec *codec, const uint8_t *packet, size_t size,
		      uint64_t timestamp, BoscVideoImage *image)
{
	unsigned row, column;
	size_t luma;
	int ret;

	if (!codec || codec->encoder || codec->drained || !packet || !image ||
	    size < 3 || size > 2 * 1024 * 1024 || timestamp > INT64_MAX) {
		return -EINVAL;
	}
	*image = (BoscVideoImage){ 0 };
	if (codec->first && (packet[0] & 1)) {
		return -EBADMSG;
	}
	if (!(packet[0] & 1)) {
		if (size < 10 || packet[3] != 0x9d || packet[4] != 0x01 ||
		    packet[5] != 0x2a ||
		    ((packet[6] | (packet[7] << 8)) & 0x3fffU) !=
			    codec->width ||
		    ((packet[8] | (packet[9] << 8)) & 0x3fffU) !=
			    codec->height) {
			return -EBADMSG;
		}
	}
	av_packet_unref(codec->packet);
	if (av_new_packet(codec->packet, size) < 0) {
		return -ENOMEM;
	}
	memcpy(codec->packet->data, packet, size);
	codec->packet->pts = timestamp;
	ret = avcodec_send_packet(codec->context, codec->packet);
	av_packet_unref(codec->packet);
	if (ret < 0 ||
	    avcodec_receive_frame(codec->context, codec->frame) < 0 ||
	    codec->frame->width != (int)codec->width ||
	    codec->frame->height != (int)codec->height ||
	    codec->frame->format != AV_PIX_FMT_YUV420P ||
	    codec->frame->decode_error_flags || codec->frame->pts < 0) {
		av_frame_unref(codec->frame);
		return -EBADMSG;
	}
	luma = (size_t)codec->width * codec->height;
	image->data = malloc(luma * 3 / 2);
	if (!image->data) {
		av_frame_unref(codec->frame);
		return -ENOMEM;
	}
	for (row = 0; row < codec->height; row++) {
		memcpy(image->data + row * codec->width,
		       codec->frame->data[0] + row * codec->frame->linesize[0],
		       codec->width);
	}
	for (row = 0; row < codec->height / 2; row++) {
		for (column = 0; column < codec->width / 2; column++) {
			image->data[luma + row * codec->width + column * 2] =
				codec->frame
					->data[1]
					      [row * codec->frame->linesize[1] +
					       column];
			image->data[luma + row * codec->width + column * 2 +
				    1] =
				codec->frame
					->data[2]
					      [row * codec->frame->linesize[2] +
					       column];
		}
	}
	image->size = luma * 3 / 2;
	image->timestamp = codec->frame->pts;
	av_frame_unref(codec->frame);
	codec->first = false;
	return 0;
}

int bosc_video_codec_drain(BoscVideoCodec *codec)
{
	int ret;

	if (!codec || codec->drained) {
		return -EINVAL;
	}
	ret = codec->encoder ? avcodec_send_frame(codec->context, NULL) :
			       avcodec_send_packet(codec->context, NULL);
	if (ret < 0) {
		return -EIO;
	}
	ret = codec->encoder ?
		      avcodec_receive_packet(codec->context, codec->packet) :
		      avcodec_receive_frame(codec->context, codec->frame);
	codec->drained = true;
	return ret == AVERROR_EOF ? 0 : -EIO;
}

int bosc_video_source_nv12(uint8_t *image, size_t capacity, unsigned width,
			   unsigned height, uint32_t session, uint32_t frame)
{
	uint8_t identity[16];
	uint32_t crc = UINT32_MAX;
	unsigned index, bit, row, column;
	size_t luma = (size_t)width * height;

	if (!image ||
	    !((width == 320 && height == 240) ||
	      (width == 640 && height == 480)) ||
	    capacity < luma * 3 / 2) {
		return -EINVAL;
	}
	memcpy(identity, "1CBA", 4);
	for (index = 0; index < 4; index++) {
		identity[4 + index] = session >> (8 * index);
		identity[8 + index] = frame >> (8 * index);
	}
	for (index = 0; index < 12; index++) {
		crc ^= identity[index];
		for (bit = 0; bit < 8; bit++) {
			crc = crc & 1 ? (crc >> 1) ^ 0xedb88320U : crc >> 1;
		}
	}
	crc = ~crc;
	for (index = 0; index < 4; index++) {
		identity[12 + index] = crc >> (8 * index);
	}
	for (row = 0; row < height; row++) {
		for (column = 0; column < width; column++) {
			image[row * width + column] =
				48 +
				16 * ((column / 32 + row / 32 + (frame & 7)) %
				      10);
		}
	}
	for (index = 0; index < 128; index++) {
		for (row = 0; row < 8; row++) {
			memset(image + (index / 16 * 8 + row) * width +
				       index % 16 * 8,
			       identity[index / 8] & (1U << (index % 8)) ? 224 :
									   32,
			       8);
		}
	}
	for (row = 0; row < height / 2; row++) {
		for (column = 0; column < width / 2; column++) {
			image[luma + row * width + 2 * column] =
				row < 32 && column < 64 ?
					128 :
					80 + 16 * ((column / 16 + (frame & 7)) %
						   7);
			image[luma + row * width + 2 * column + 1] =
				row < 32 && column < 64 ?
					128 :
					80 + 16 * ((row / 16 + (frame & 7)) %
						   7);
		}
	}
	return 0;
}
