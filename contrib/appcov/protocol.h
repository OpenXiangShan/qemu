/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef APPCOV_PROTOCOL_H
#define APPCOV_PROTOCOL_H

#include <stdint.h>
#include <stddef.h>

/*
 * Private application-layer protocol; all fields are little endian.
 * Keep byte-identical to workload-builder/tools/appcov-protocol.h.
 * The local copy lets each repository build without its sibling checkout.
 */
#define APPCOV_MAGIC UINT64_C(0x415050434f563031)
#define APPCOV_VERSION 1
#define APPCOV_MARKER UINT32_C(0x01b01013) /* slli zero, zero, 27 */
#define APPCOV_RUN_ID_SIZE 64
#define APPCOV_HASH_SIZE 65

enum appcov_operation {
    APPCOV_PREPARE = 1,
    APPCOV_FINISH = 2,
    APPCOV_CANCEL = 3,
    APPCOV_QUERY = 4,
};
enum appcov_status {
    APPCOV_NO_PLUGIN = 0,
    APPCOV_OK = 1,
    APPCOV_ERROR = 2,
};

struct appcov_request {
    uint64_t magic;
    uint32_t version;
    uint32_t size;
    uint32_t operation;
    uint32_t status;
    uint64_t sequence;
    uint64_t pid;
    uint64_t initial_pc;
    uint64_t initial_sp;
    uint64_t random_address;
    uint64_t load_bias;
    uint32_t wait_status;
    uint32_t reserved;
    uint8_t random_bytes[16];
    char elf_sha256[APPCOV_HASH_SIZE];
    char run_id[APPCOV_RUN_ID_SIZE];
    char reason[128];
    uint8_t padding[7];
};
_Static_assert(sizeof(struct appcov_request) == 360, "appcov protocol layout");
_Static_assert(offsetof(struct appcov_request, status) == 20, "status offset");

/* Runtime index records: sorted addresses, exactly 16 bytes each. */
struct appcov_instruction {
    uint64_t address;
    uint32_t opcode;
    uint8_t length;
    uint8_t reserved[3];
};
_Static_assert(sizeof(struct appcov_instruction) == 16, "index layout");
#endif
