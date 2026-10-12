#ifndef AIOS_HPP
#define AIOS_HPP
#include "aios.h"
#include <memory>
#include <stdexcept>
#include <string>

namespace aios {
class Client {
    struct Deleter { void operator()(aios_client* p) const { aios_client_free(p); } };
    std::unique_ptr<aios_client, Deleter> handle_;
public:
    Client(const std::string& endpoint, const std::string& token)
        : handle_(aios_client_new(endpoint.c_str(), token.c_str())) {
        if (!handle_) throw std::runtime_error("Cannot initialize AIOS client");
    }
    Client(const Client&) = delete;
    Client& operator=(const Client&) = delete;
    Client(Client&&) noexcept = default;
    Client& operator=(Client&&) noexcept = default;

    std::string call(const std::string& method, const std::string& params = "{}") const {
        char* raw = nullptr;
        auto status = aios_rpc(handle_.get(), method.c_str(), params.c_str(), &raw);
        std::unique_ptr<char, decltype(&aios_string_free)> output(raw, &aios_string_free);
        std::string result = raw ? raw : "AIOS internal/ABI error";
        if (status != 0) throw std::runtime_error(result);
        return result;
    }
};
}
#endif
