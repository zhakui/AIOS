#ifndef AIOS_H
#define AIOS_H
#include <stdint.h>

#if defined(_WIN32)
#define AIOS_API __declspec(dllimport)
#else
#define AIOS_API
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct aios_client aios_client;

/* Blocking API v1. Strings are NUL-terminated UTF-8. NULL means construction failed. */
AIOS_API aios_client *aios_client_new(const char *endpoint, const char *token);
AIOS_API void aios_client_free(aios_client *client);
/* Output: {"api_version":"1","result":...} or {"api_version":"1","error":...}.
 * Returns 0 success, 1 structured error, -1 invalid output pointer/internal panic.
 * Always free non-NULL *out_json using aios_string_free, not libc free().
 * Calls may share a live client; never destroy a client concurrently with calls. */
AIOS_API int32_t aios_rpc(const aios_client *client, const char *method,
                        const char *params_json, char **out_json);
AIOS_API void aios_string_free(char *value);
AIOS_API uint32_t aios_abi_version(void);

#ifdef __cplusplus
}
#endif
#endif
