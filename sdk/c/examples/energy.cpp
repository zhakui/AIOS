#include "aios.hpp"
#include <cstdlib>
#include <iostream>

int main() {
    const char* token = std::getenv("AIOS_APP_TOKEN");
    const char* endpoint = std::getenv("AIOS_ENDPOINT");
    if (!token) return 1;
    try {
        aios::Client client(endpoint ? endpoint : "http://127.0.0.1:8765", token);
        std::cout << client.call("vehicle.read", R"({"signal":"vehicle.energy.battery_percent"})") << '\n';
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
