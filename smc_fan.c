// smc_fan.c — 极简 SMC 风扇/温度工具（Apple Silicon）
// 编译: clang -O2 -framework IOKit -o smc_fan smc_fan.c
// 用法:
//   smc_fan temp          打印最高 CPU/GPU 温度（°C）
//   smc_fan fans          打印每个风扇的状态（机器可读格式）
//   smc_fan set <rpm>     强制所有风扇转速（需要 sudo）
//   smc_fan auto          恢复系统自动控制（需要 sudo）
//   smc_fan sensors       列出所有温度传感器键值（调试用）

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <IOKit/IOKitLib.h>
#include <sys/stat.h>

#define KERNEL_INDEX_SMC 2
#define SMC_CMD_READ_BYTES 5
#define SMC_CMD_WRITE_BYTES 6
#define SMC_CMD_READ_INDEX 8
#define SMC_CMD_READ_KEYINFO 9

typedef struct { char major, minor, build, reserved[1]; UInt16 release; } SMCVers;
typedef struct { UInt16 version, length; UInt32 cpuPLimit, gpuPLimit, memPLimit; } SMCPLimit;
typedef struct { UInt32 dataSize; UInt32 dataType; char dataAttributes; } SMCKeyInfo;
typedef struct {
    UInt32 key;
    SMCVers vers;
    SMCPLimit pLimitData;
    SMCKeyInfo keyInfo;
    char result, status, data8;
    UInt32 data32;
    unsigned char bytes[32];
} SMCKeyData;

static io_connect_t g_conn;

static UInt32 str2u32(const char *s) {
    return ((UInt32)s[0] << 24) | ((UInt32)s[1] << 16) | ((UInt32)s[2] << 8) | (UInt32)s[3];
}
static void u32_2str(UInt32 v, char *out) {
    out[0] = (v >> 24) & 0xff; out[1] = (v >> 16) & 0xff;
    out[2] = (v >> 8) & 0xff;  out[3] = v & 0xff; out[4] = 0;
}

static kern_return_t smc_call(SMCKeyData *in, SMCKeyData *out) {
    size_t outSize = sizeof(SMCKeyData);
    return IOConnectCallStructMethod(g_conn, KERNEL_INDEX_SMC, in, sizeof(SMCKeyData), out, &outSize);
}

static int smc_open(void) {
    io_service_t svc = IOServiceGetMatchingService(0, IOServiceMatching("AppleSMC"));
    if (!svc) { fprintf(stderr, "error: AppleSMC service not found\n"); return -1; }
    kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 0, &g_conn);
    IOObjectRelease(svc);
    if (kr != KERN_SUCCESS) { fprintf(stderr, "error: IOServiceOpen failed (0x%x)\n", kr); return -1; }
    return 0;
}

// 返回 0 成功；keyinfo 写入 *info
static int key_info(UInt32 key, SMCKeyInfo *info) {
    SMCKeyData in = {0}, out = {0};
    in.key = key;
    in.data8 = SMC_CMD_READ_KEYINFO;
    if (smc_call(&in, &out) != KERN_SUCCESS || out.result != 0) return -1;
    *info = out.keyInfo;
    return 0;
}

static int read_bytes(UInt32 key, SMCKeyInfo *info, unsigned char *bytes) {
    if (key_info(key, info) != 0) return -1;
    SMCKeyData in = {0}, out = {0};
    in.key = key;
    in.keyInfo.dataSize = info->dataSize;
    in.data8 = SMC_CMD_READ_BYTES;
    if (smc_call(&in, &out) != KERN_SUCCESS || out.result != 0) return -1;
    memcpy(bytes, out.bytes, info->dataSize > 32 ? 32 : info->dataSize);
    return 0;
}

// 按类型解码为 double；不认识的类型返回 -1
static int read_val(const char *keystr, double *val) {
    SMCKeyInfo info; unsigned char b[32] = {0};
    if (read_bytes(str2u32(keystr), &info, b) != 0) return -1;
    char type[5]; u32_2str(info.dataType, type);
    if (strcmp(type, "flt ") == 0 && info.dataSize == 4) {
        float f; memcpy(&f, b, 4); *val = f; return 0;
    }
    if (strcmp(type, "ui8 ") == 0) { *val = b[0]; return 0; }
    if (strcmp(type, "ui16") == 0) { *val = (b[0] << 8) | b[1]; return 0; }
    if (strcmp(type, "ui32") == 0) { *val = ((UInt32)b[0] << 24) | (b[1] << 16) | (b[2] << 8) | b[3]; return 0; }
    if (strcmp(type, "fpe2") == 0 && info.dataSize == 2) { *val = ((b[0] << 8) | b[1]) / 4.0; return 0; }
    if (strcmp(type, "flag") == 0) { *val = b[0]; return 0; }
    return -1;
}

static int write_bytes(UInt32 key, const unsigned char *bytes, UInt32 size) {
    SMCKeyData in = {0}, out = {0};
    in.key = key;
    in.keyInfo.dataSize = size;
    in.data8 = SMC_CMD_WRITE_BYTES;
    memcpy(in.bytes, bytes, size);
    kern_return_t kr = smc_call(&in, &out);
    if (kr != KERN_SUCCESS || out.result != 0) {
        fprintf(stderr, "error: write failed (kr=0x%x smc=%d) — 需要 sudo?\n", kr, out.result);
        return -1;
    }
    return 0;
}

// 按目标键的实际类型写入数值（支持 flt / ui8 / flag）
static int write_val(const char *keystr, double val) {
    UInt32 key = str2u32(keystr);
    SMCKeyInfo info;
    if (key_info(key, &info) != 0) {
        fprintf(stderr, "error: key %s not found\n", keystr);
        return -1;
    }
    char type[5]; u32_2str(info.dataType, type);
    unsigned char b[32] = {0};
    if (strcmp(type, "flt ") == 0 && info.dataSize == 4) {
        float f = (float)val; memcpy(b, &f, 4);
        return write_bytes(key, b, 4);
    }
    if (strcmp(type, "ui8 ") == 0 || strcmp(type, "flag") == 0) {
        b[0] = (unsigned char)val;
        return write_bytes(key, b, info.dataSize ? info.dataSize : 1);
    }
    fprintf(stderr, "error: unsupported write type '%s' for %s\n", type, keystr);
    return -1;
}

static int fan_count(void) {
    double n;
    if (read_val("FNum", &n) != 0) return 0;
    return (int)n;
}

#define KEY_CACHE "/tmp/fanctl_sensor_keys"
#define MAX_SENSORS 512

// 遍历全部键（约数千次 IOKit 调用，~190ms），把命中的传感器键写入缓存
static int enumerate_sensors(char keys[][5]) {
    double count;
    if (read_val("#KEY", &count) != 0) return -1;
    int n = 0;
    for (UInt32 i = 0; i < (UInt32)count && n < MAX_SENSORS; i++) {
        SMCKeyData in = {0}, out = {0};
        in.data8 = SMC_CMD_READ_INDEX;
        in.data32 = i;
        if (smc_call(&in, &out) != KERN_SUCCESS) continue;
        char ks[5]; u32_2str(out.key, ks);
        if (ks[0] != 'T') continue;
        if (ks[1] != 'p' && ks[1] != 'g' && ks[1] != 'c') continue; // CPU/GPU/其他核心温度
        double v;
        if (read_val(ks, &v) != 0) continue;
        if (v < 5.0 || v > 125.0) continue; // 过滤无效值
        memcpy(keys[n++], ks, 5);
    }
    FILE *f = fopen(KEY_CACHE, "w");
    if (f) {
        for (int i = 0; i < n; i++) fprintf(f, "%s\n", keys[i]);
        fclose(f);
        chmod(KEY_CACHE, 0644);
    }
    return n;
}

static int load_cached_keys(char keys[][5]) {
    FILE *f = fopen(KEY_CACHE, "r");
    if (!f) return -1;
    int n = 0;
    char line[16];
    while (n < MAX_SENSORS && fgets(line, sizeof(line), f)) {
        if (strlen(line) >= 4) {
            memcpy(keys[n], line, 4);
            keys[n][4] = 0;
            n++;
        }
    }
    fclose(f);
    return n > 0 ? n : -1;
}

// 取所有温度传感器最大值；非 verbose 时优先用键缓存（~2ms），缓存失效则重新枚举
static double max_temp(int verbose) {
    char keys[MAX_SENSORS][5];
    int n = -1;
    if (!verbose) n = load_cached_keys(keys);
    if (n < 0) n = enumerate_sensors(keys);
    if (n < 0) return -1;
    double best = -1;
    int valid = 0;
    for (int i = 0; i < n; i++) {
        double v;
        if (read_val(keys[i], &v) != 0) continue;
        if (v < 5.0 || v > 125.0) continue;
        valid++;
        if (verbose) printf("%s = %.1f\n", keys[i], v);
        if (v > best) best = v;
    }
    // 缓存里的键大量失效（如系统更新后键位变化）则重新枚举一次
    if (!verbose && valid * 2 < n) {
        n = enumerate_sensors(keys);
        for (int i = 0; i < n; i++) {
            double v;
            if (read_val(keys[i], &v) == 0 && v >= 5.0 && v <= 125.0 && v > best) best = v;
        }
    }
    return best;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: smc_fan temp|fans|sensors|set <rpm>|auto\n");
        return 1;
    }
    if (smc_open() != 0) return 1;
    const char *cmd = argv[1];

    if (strcmp(cmd, "temp") == 0) {
        double t = max_temp(0);
        if (t < 0) { fprintf(stderr, "error: no temp sensors\n"); return 1; }
        printf("%.1f\n", t);
    } else if (strcmp(cmd, "sensors") == 0) {
        max_temp(1);
    } else if (strcmp(cmd, "fans") == 0) {
        int n = fan_count();
        for (int f = 0; f < n; f++) {
            char k[5]; double ac = -1, tg = -1, mn = -1, mx = -1, md = -1;
            snprintf(k, 5, "F%dAc", f); read_val(k, &ac);
            snprintf(k, 5, "F%dTg", f); read_val(k, &tg);
            snprintf(k, 5, "F%dMn", f); read_val(k, &mn);
            snprintf(k, 5, "F%dMx", f); read_val(k, &mx);
            snprintf(k, 5, "F%dMd", f); read_val(k, &md);
            printf("fan%d actual=%.0f target=%.0f min=%.0f max=%.0f mode=%.0f\n", f, ac, tg, mn, mx, md);
        }
        if (n == 0) { fprintf(stderr, "error: no fans found\n"); return 1; }
    } else if (strcmp(cmd, "set") == 0 && argc >= 3) {
        double rpm = atof(argv[2]);
        int n = fan_count();
        if (n <= 0) { fprintf(stderr, "error: no fans found\n"); return 1; }
        for (int f = 0; f < n; f++) {
            char kmn[5], kmx[5], kmd[5], ktg[5];
            snprintf(kmn, 5, "F%dMn", f); snprintf(kmx, 5, "F%dMx", f);
            snprintf(kmd, 5, "F%dMd", f); snprintf(ktg, 5, "F%dTg", f);
            double mn = 0, mx = 0;
            read_val(kmn, &mn); read_val(kmx, &mx);
            double clamped = rpm;
            if (mx > 0 && clamped > mx) clamped = mx;   // 永不超过硬件上限
            if (mn > 0 && clamped < mn) clamped = mn;   // 永不低于硬件下限
            if (write_val(kmd, 1) != 0) return 1;
            if (write_val(ktg, clamped) != 0) return 1;
            printf("fan%d -> %.0f rpm (forced)\n", f, clamped);
        }
    } else if (strcmp(cmd, "auto") == 0) {
        int n = fan_count();
        if (n <= 0) { fprintf(stderr, "error: no fans found\n"); return 1; }
        for (int f = 0; f < n; f++) {
            char kmd[5]; snprintf(kmd, 5, "F%dMd", f);
            if (write_val(kmd, 0) != 0) return 1;
            printf("fan%d -> auto\n", f);
        }
    } else {
        fprintf(stderr, "usage: smc_fan temp|fans|sensors|set <rpm>|auto\n");
        return 1;
    }
    IOServiceClose(g_conn);
    return 0;
}
