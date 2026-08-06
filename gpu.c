//
// Created by justanhduc on 11/10/20.
//

#include <stdlib.h>
#include <nvml.h>
#include <string.h>

#include "main.h"

#define TS_VISIBLE_DEVICES "TS_VISIBLE_DEVICES"

static int free_percentage = 90;
static int num_total_gpus;
static int *used_gpus = 0;

static void set_cuda_env() {
    unsetenv("CUDA_VISIBLE_DEVICES");
    setenv("CUDA_DEVICE_ORDER", "PCI_BUS_I", 1);
}

void initGPU() {
    unsigned int nDevices;
    nvmlReturn_t result;

    set_cuda_env();
    result = nvmlInit();
    if (NVML_SUCCESS != result)
        error("Failed to initialize NVML: %s", nvmlErrorString(result));

    result = nvmlDeviceGetCount_v2(&nDevices);
    if (NVML_SUCCESS != result) {
        error("Failed to get device count: %s", nvmlErrorString(result));
        goto Error;
    }
    num_total_gpus = (int) nDevices;
    used_gpus = (int *) malloc(num_total_gpus * sizeof(int));
    memset(used_gpus, 0, num_total_gpus * sizeof(int));  /* 0 is not in used, 1 is in used */
    result = nvmlShutdown();
    if (NVML_SUCCESS != result)
        error("Failed to shutdown NVML: %s", nvmlErrorString(result));
    return;

    Error:
        result = nvmlShutdown();
        if (NVML_SUCCESS != result)
            error("Failed to shutdown NVML: %s", nvmlErrorString(result));
}

static int getVisibleGpus(int *visibility) {
    const char* tmp = getenv(TS_VISIBLE_DEVICES);

    if (tmp) {
        char* visFlag = malloc(strlen(tmp) + 1);
        strcpy(visFlag, tmp);
        int num = strtok_int(visFlag, ",", visibility);
        free(visFlag);
        return num;
    }

    for (int i = 0; i < num_total_gpus; i++)
        visibility[i] = i;

    return num_total_gpus;
}

int * getGpuList(int *num) {
    int *gpuList = 0, *visible = 0;
    int i, count = 0;
    int numVis;
    nvmlReturn_t result;

    result = nvmlInit();
    if (NVML_SUCCESS != result) {
        warning("Failed to initialize NVML: %s", nvmlErrorString(result));
        goto Error;
    }

    visible = malloc(num_total_gpus * sizeof(int));
    numVis = getVisibleGpus(visible);
    if (numVis == 0) {
        *num = 0;
        goto Error;
    }

    gpuList = (int *) malloc(numVis * sizeof(int));
    for (i = 0; i < numVis; i++) {
        if (visible[i] >= num_total_gpus)
            continue;

        nvmlMemory_t mem;
        nvmlDevice_t dev;
        result = nvmlDeviceGetHandleByIndex_v2(visible[i], &dev);
        if (result != 0) {
            warning("Failed to get GPU handle for GPU %d: %s", visible[i], nvmlErrorString(result));
            goto Error;
        }

        result = nvmlDeviceGetMemoryInfo(dev, &mem);
        if (result != 0) {
            warning("Failed to get GPU memory for GPU %d: %s", visible[i], nvmlErrorString(result));
            goto Error;
        }

        if (mem.free > free_percentage / 100. * mem.total)
            gpuList[count++] = visible[i];
    }
    free(visible);
    *num = count;
    result = nvmlShutdown();
    if (NVML_SUCCESS != result)
        warning("Failed to shutdown NVML: %s", nvmlErrorString(result));

    return gpuList;

    Error:
        /* Reached only via goto, so the success path above has already
         * returned and these are still owned by us. This runs on every
         * scheduler tick, so leaking here would accumulate steadily. */
        free(visible);
        free(gpuList);
        /* Callers read *num even when we fail; leaving it untouched would
         * hand them whatever was on the stack. */
        *num = 0;
        result = nvmlShutdown();
        if (NVML_SUCCESS != result)
            warning("Failed to shutdown NVML: %s", nvmlErrorString(result));
        return NULL;
}

/* GPU ids reach us from the command line (`-g`) and from jobs that were never
 * allocated any (their gpu_ids are all -1), so they cannot be trusted as
 * indices into used_gpus. Out-of-range ids are reported and skipped. This also
 * makes a GPU build on a host with no GPUs safe, as num_total_gpus is then 0
 * and every id is rejected. */
static int isValidGpu(int id) {
    if (used_gpus == 0 || id < 0 || id >= num_total_gpus) {
        warning("Ignoring out-of-range GPU id %i (valid range 0..%i)", id,
                num_total_gpus - 1);
        return 0;
    }
    return 1;
}

void broadcastUsedGpus(int num, const int *list) {
    if (list == 0)
        return;

    for (int i = 0; i < num; i++)
        if (isValidGpu(list[i]))
            used_gpus[list[i]] = 1;
}

void broadcastFreeGpus(int num, const int *list) {
    if (list == 0)
        return;

    for (int i = 0; i < num; i++)
        if (isValidGpu(list[i]))
            used_gpus[list[i]] = 0;
}

int isInUse(int id) {
    /* An id we cannot vouch for must never be handed out to a job */
    if (used_gpus == 0 || id < 0 || id >= num_total_gpus)
        return 1;
    return used_gpus[id];
}

void setFreePercentage(int percent) {
    free_percentage = percent;
}

int getFreePercentage() {
    return free_percentage;
}

void cleanupGpu() {
    free(used_gpus);
}
