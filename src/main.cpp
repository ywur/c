#include <winsock2.h>
#include <ws2tcpip.h>
#include <iostream>
#include <fstream>
#include <sstream>
#include <vector>
#include <thread>
#include <string>
#include <cstring>
#include "config.h"

#pragma comment(lib, "ws2_32.lib")

// Load proxies and targets from a single configuration file
void loadConfig(const std::string& filename,
                std::vector<Proxy>& proxies,
                std::vector<Target>& targets) {
    std::ifstream file(filename);
    if (!file.is_open()) {
        std::cerr << "Cannot open config file: " << filename << std::endl;
        return;
    }
    std::string line;
    bool readingProxies = true;
    while (std::getline(file, line)) {
        if (line.empty()) {
            readingProxies = false;
            continue;
        }
        std::istringstream iss(line);
        std::string ip;
        int port;
        if (readingProxies) {
            if (std::getline(iss, ip, ':')) {
                iss >> port;
                proxies.push_back({ip, port});
            }
        } else {
            if (std::getline(iss, ip, ':')) {
                iss >> port;
                targets.push_back({ip, port});
            }
        }
    }
    file.close();
}

// Send a single UDP packet from a proxy to a target
void sendPacket(const Proxy& proxy, const Target& target, const std::string& data) {
    // Create UDP socket
    SOCKET sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock == INVALID_SOCKET) {
        std::cerr << "Socket creation failed: " << WSAGetLastError() << std::endl;
        return;
    }

    // Prepare proxy address
    sockaddr_in proxyAddr{};
    proxyAddr.sin_family = AF_INET;
    proxyAddr.sin_port = htons(proxy.port);
    inet_pton(AF_INET, proxy.ip.c_str(), &proxyAddr.sin_addr);

    // Prepare target address (optional, used if proxy forwards)
    sockaddr_in targetAddr{};
    targetAddr.sin_family = AF_INET;
    targetAddr.sin_port = htons(target.port);
    inet_pton(AF_INET, target.ip.c_str(), &targetAddr.sin_addr);

    // Send data to proxy
    int sent = sendto(sock, data.c_str(), static_cast<int>(data.size()), 0,
                      reinterpret_cast<sockaddr*>(&proxyAddr), sizeof(proxyAddr));
    if (sent == SOCKET_ERROR) {
        std::cerr << "sendto failed: " << WSAGetLastError() << std::endl;
    }

    // Close socket
    closesocket(sock);
}

// Thread worker that uses a proxy to send packets to all targets
void proxyWorker(const Proxy& proxy, const std::vector<Target>& targets,
                 const std::string& payload) {
    for (const auto& t : targets) {
        sendPacket(proxy, t, payload);
    }
}

int main() {
    // Initialize Winsock
    WSADATA wsaData{};
    if (WSAStartup(MAKEWORD(2,2), &wsaData) != 0) {
        std::cerr << "WSAStartup failed." << std::endl;
        return 1;
    }

    std::vector<Proxy> proxies;
    std::vector<Target> targets;
    loadConfig("config.txt", proxies, targets);

    // Payload to send
    std::string payload = "Hello from C2!";

    // Create a thread per proxy
    std::vector<std::thread> threads;
    for (const auto& p : proxies) {
        threads.emplace_back(proxyWorker, std::ref(p), std::ref(targets), std::ref(payload));
    }

    // Wait for all threads
    for (auto& th : threads) {
        th.join();
    }

    WSACleanup();
    std::cout << "All packets sent." << std::endl;
    return 0;
}