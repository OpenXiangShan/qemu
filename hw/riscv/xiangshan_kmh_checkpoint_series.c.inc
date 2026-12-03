/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Included in the native producer; no host objects enter the portable ABI. */

static bool kmh_file_identity(const char *path, uint64_t *size, char **hex,
                              Error **errp)
{
    g_autoptr(GChecksum) sum = g_checksum_new(G_CHECKSUM_SHA256);
    g_autofree uint8_t *buf = g_malloc(MiB);
    struct stat st;
    int fd = open(path, O_RDONLY | O_BINARY);
    ssize_t n;

    if (fd < 0) {
        error_setg_errno(errp, errno, "open checkpoint component %s", path);
        return false;
    }
    if (fstat(fd, &st) < 0) {
        error_setg_errno(errp, errno, "stat checkpoint component");
        close(fd);
        return false;
    }
    while ((n = read(fd, buf, MiB)) != 0) {
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            error_setg_errno(errp, errno, "read checkpoint component");
            close(fd);
            return false;
        }
        g_checksum_update(sum, buf, n);
    }
    close(fd);
    *size = st.st_size;
    *hex = g_strdup(g_checksum_get_string(sum));
    return true;
}

static bool kmh_sync_dir(const char *path, Error **errp)
{
    int fd = open(path, O_RDONLY | O_DIRECTORY);
    int ret = fd < 0 ? -1 : fsync(fd);
    int saved_errno = errno;

    if (fd >= 0) {
        close(fd);
    }
    if (ret < 0) {
        error_setg_errno(errp, saved_errno, "sync checkpoint directory %s", path);
    }
    return ret == 0;
}

#ifdef CONFIG_MY_VIRTIO
static bool kmh_freeze_disk(const char *source, const char *dest, Error **errp)
{
    g_autofree uint8_t *buf = g_malloc(MiB);
    int in = -1, out = -1;
    struct stat st;
    bool ok = false;
    ssize_t n;
    off_t pos = 0;

    in = open(source, O_RDWR | O_BINARY);
    out = open(dest, O_WRONLY | O_CREAT | O_EXCL | O_BINARY, 0444);
    if (in < 0 || out < 0 || fstat(in, &st) < 0 || fsync(in) < 0) {
        goto fail;
    }
#ifdef CONFIG_LINUX
    if (ioctl(out, FICLONE, in) == 0) {
        goto sync;
    }
#endif
    /* Full reads preserve logical bytes; skip zero chunks to keep raw sparse. */
    while ((n = read(in, buf, MiB)) != 0) {
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            goto fail;
        }
        if (!buffer_is_zero(buf, n)) {
            ssize_t done = 0;
            while (done < n) {
                ssize_t written = pwrite(out, buf + done, n - done, pos + done);
                if (written < 0 && errno == EINTR) {
                    continue;
                }
                if (written <= 0) {
                    goto fail;
                }
                done += written;
            }
        }
        pos += n;
    }
    if (ftruncate(out, st.st_size) < 0) {
        goto fail;
    }
#ifdef CONFIG_LINUX
sync:
#endif
    if (fsync(out) < 0) {
        goto fail;
    }
    ok = true;
    goto end;
fail:
    error_setg_errno(errp, errno ? errno : EIO, "freeze checkpoint backing disk");
end:
    if (in >= 0) {
        close(in);
    }
    if (out >= 0) {
        close(out);
    }
    if (!ok) {
        unlink(dest);
    }
    return ok;
}
#endif

static bool kmh_series_save(XiangshanKmhState *s, Error **errp)
{
    g_autofree char *name = g_strdup_printf("%06" PRIu64,
                                           kmh_cpt.save_sequence + 1);
    g_autofree char *final = g_build_filename(s->checkpoint_path, name, NULL);
    g_autofree char *template = g_strdup_printf("%s/.%s-XXXXXX",
                                                s->checkpoint_path, name);
    g_autofree char *image = NULL, *disk = NULL, *meta = NULL;
    g_autofree char *hex = NULL;
    g_autoptr(QDict) info = qdict_new();
    QList *harts = qlist_new();
    g_autoptr(GString) json = NULL;
    uint64_t size;
    bool ok = false;
    int fd = -1;

    qdict_put(info, "harts", harts);
    if (g_file_test(final, G_FILE_TEST_EXISTS) || !g_mkdtemp(template)) {
        error_setg_errno(errp, errno ? errno : EEXIST,
                         "cannot reserve checkpoint series member");
        return false;
    }
    image = g_build_filename(template, "checkpoint.zst", NULL);
    disk = g_build_filename(template, "disk.frozen", NULL);
    meta = g_build_filename(template, "metadata.json", NULL);
    qdict_put_int(info, "version", 1);
    qdict_put_int(info, "sequence", kmh_cpt.save_sequence + 1);
    qdict_put_int(info, "ram_bytes", MACHINE(s)->ram_size);
    qdict_put_int(info, "trigger_hart", kmh_cpt.trigger_hartid);
#ifdef CONFIG_MY_VIRTIO
    if (s->my_virtio_blk) {
        const char *source = my_virtio_blk_checkpoint_image_path();
        uint8_t *dir = kmh_ram_ptr(s, KMH_DEVICE_STATE_BASE,
                                   KMH_DEVICE_STATE_SIZE, errp);
        uint8_t *identity = NULL;
        if (!dir) {
            goto end;
        }
        for (unsigned i = 0; i < get_le32(dir + 24); i++) {
            uint8_t *entry = dir + KMH_CPT_HEADER_SIZE + i * KMH_CPT_ENTRY_SIZE;
            if (get_le32(entry) == KMH_CPT_SECTION_BLK_IMAGE) {
                identity = dir + get_le64(entry + 8);
            }
        }
        if (!source || !identity || !kmh_freeze_disk(source, disk, errp) ||
            !kmh_file_identity(disk, &size, &hex, errp)) {
            if (errp && !*errp) {
                error_setg(errp, "missing checkpoint backing identity");
            }
            goto end;
        }
        g_autofree char *expected = g_malloc(65);
        for (unsigned i = 0; i < 32; i++) {
            snprintf(expected + 2 * i, 3, "%02x", identity[16 + i]);
        }
        if (size != get_le64(identity + 8) || strcmp(hex, expected)) {
            error_setg(errp, "frozen backing differs from the encoded identity");
            goto end;
        }
        qdict_put_str(info, "disk_sha256", hex);
        qdict_put_int(info, "disk_bytes", size);
        g_clear_pointer(&hex, g_free);
    }
#endif
    for (unsigned h = 0; h < kmh_cpt.active_hart_count; h++) {
        RISCVCPU *cpu = RISCV_CPU(cpu_by_arch_id(h));
        QDict *record = qdict_new();
        qdict_put_int(record, "hart", h);
        /* Strings retain the entire unsigned 64-bit counter/PC in JSON. */
        g_autofree char *count = g_strdup_printf("%" PRIu64,
                                                cpu->env.profiling_insns);
        g_autofree char *pc = g_strdup_printf("0x%" PRIx64,
                                             (uint64_t)cpu->env.pc);
        qdict_put_str(record, "instructions", count);
        qdict_put_str(record, "pc", pc);
        qdict_put_int(record, "priv", cpu->env.priv);
        qdict_put_bool(record, "virt", cpu->env.virt_enabled);
        qlist_append(harts, record);
    }
    if (!kmh_zstd_save(s, image, errp) ||
        !kmh_file_identity(image, &size, &hex, errp)) {
        goto end;
    }
    qdict_put_str(info, "checkpoint_sha256", hex);
    qdict_put_int(info, "checkpoint_bytes", size);
    json = qobject_to_json_pretty(QOBJECT(info), true);
    fd = open(meta, O_WRONLY | O_CREAT | O_EXCL, 0444);
    if (fd < 0 || qemu_write_full(fd, json->str, json->len) != json->len ||
        fsync(fd) < 0) {
        error_setg_errno(errp, errno ? errno : EIO, "write checkpoint metadata");
        goto end;
    }
    close(fd);
    fd = -1;
    if (!kmh_sync_dir(template, errp)) {
        goto end;
    }
    if (rename(template, final) < 0) {
        error_setg_errno(errp, errno, "publish checkpoint series member");
        goto end;
    }
    /* A parent sync failure is fatal, but the already published set is valid. */
    if (!kmh_sync_dir(s->checkpoint_path, errp)) {
        return false;
    }
    info_report("checkpoint: series member committed: %s", final);
    ok = true;
end:
    if (fd >= 0) {
        close(fd);
    }
    if (!ok) {
        g_autofree char *tmp = g_strdup_printf("%s.tmp", image);
        unlink(tmp);
        unlink(image);
        unlink(disk);
        unlink(meta);
        rmdir(template);
    }
    return ok;
}

static bool kmh_guest_control(RISCVCPU *cpu, uint32_t insn)
{
    XiangshanKmhState *s = kmh_cpt.machine;
    CPURISCVState *env = &cpu->env;
    unsigned mode;
    target_ulong hart;

    if (!s) {
        return false;
    }
    mode = kmh_cpt.restore_path ? 2 : (s->checkpoint_path ? 1 : 0);
    /* An explicit capture path still permits checkpointing a restored VM. */
    if (insn == 0x0000006b && mode == 2 && !s->checkpoint_path) {
        env->pc += 4;
        return true;
    }
    if (insn != 0x000b006b) {
        return false;
    }
    BQL_LOCK_GUARD();
    hart = env->gpr[10];
    env->gpr[10] = hart < kmh_cpt.active_hart_count ? 0 : -EINVAL;
    env->gpr[11] = hart < kmh_cpt.active_hart_count ?
        qatomic_read(&RISCV_CPU(cpu_by_arch_id(hart))->env.profiling_insns) : 0;
    env->gpr[12] = mode;
    env->gpr[13] = kmh_cpt.save_result;
    env->gpr[14] = kmh_cpt.save_sequence;
    /* Legacy callers keep ABI 1; ABI 2 acknowledges marker-status support. */
    env->gpr[15] = env->gpr[16] == KMH_CPT_QUERY_STATUS_COOKIE &&
                   env->gpr[17] == KMH_CPT_MARKER_STATUS_ABI ?
                   KMH_CPT_QUERY_STATUS_ABI : 1;
    env->pc += 4;
    return true;
}
