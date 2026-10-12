#include "aios.h"
#include <stdio.h>
#include <stdlib.h>

int main(void) {
    const char *token = getenv("AIOS_APP_TOKEN");
    const char *endpoint = getenv("AIOS_ENDPOINT");
    if (!token) { fputs("Set AIOS_APP_TOKEN to an application credential\n", stderr); return 1; }
    aios_client *client = aios_client_new(endpoint ? endpoint : "http://127.0.0.1:8765", token);
    if (!client) return 1;
    char *response = NULL;
    /* Start the app via CLI before calling this read-only example. */
    int status = aios_rpc(client, "vehicle.read", "{\"signal\":\"vehicle.energy.battery_percent\"}", &response);
    if (response) { puts(response); aios_string_free(response); }
    aios_client_free(client);
    return status == 0 ? 0 : 1;
}
