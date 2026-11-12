# BOSC video extension version 1

Experimental IDs 0xff01 (capture) and 0xff02 (TX) reuse the v10 commandq,
eventq, resource IDs, guest-pages scatterlists, cookies and reset rules.
They are local devices, not virtio-video v10 encoder devices. The two
capture endpoints use identical wire behavior. Their source/backend
selection is a host configuration detail.

Config offsets 0 and 4 are max_streams=1 and caps_length. Offset 8 is
extension version=1 (all little endian u32). QUERY_CAPS returns an eight
byte success header. Formats are negotiated before attaching resources
with STREAM_SET_PARAMS on MAIN, followed by TLV 0x80000001, length 24:
format, width, height, session, version=1, reserved=0 (six u32 values).
Formats are NV12=1, VP8=2, YUYV=3. Capture supports NV12/YUYV, TX supports
VP8/YUYV, at 320x240 or 640x480. VP8 capacity is 2 MiB. Raw capacity is
the packed image size; the guest pages may include alignment padding.
Session is opaque backend metadata, not a device connection identifier.

Capture has only OUTPUT (2), TX only INPUT (1). Both support three
resources. Resource attachment containers retain their numeric v10
positions: RAW_SET for INPUT and CODED_SET for OUTPUT; on these local
devices they identify storage queues regardless of pixel format.
One backing buffer contains each image or packet. RESOURCE_QUEUE uses
only offsets[0]=0 and data_sizes[0]; capture completion returns the actual
raw image size, TX input supplies the actual packet length. Frame flags
are zero. Commands on the unused queue are errors. OPEN stream_type=1,
CLOSE, DRAIN and QUEUE_RESET retain their v10 shapes. Stopping either
loopback endpoint invalidates that backend session; a new RX start is
required before TX can submit again. Guest reset stops backend access
before freeing resource storage. Completion tokens never identify a
new request after an old generation is canceled.
