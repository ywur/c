#pragma once
#include <string>
#include <vector>

struct Proxy {
    std::string ip;
    int port;
};

struct Target {
    std::string ip;
    int port;
};