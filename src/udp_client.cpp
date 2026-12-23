#include "udp_client.h"
#include <iostream>
#include <cstring>
#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#define CLOSESOCKET closesocket
#else
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <unistd.h>
#define CLOSESOCKET close
#endif

UDPClient::UDPClient(EOS_HConnect connectHandle)
    : m_handle(connectHandle)
{
#ifdef _WIN32
    WSADATA wsaData{};
    if (WSAStartup(MAKEWORD(2, 2), &wsaData) != 0) {
        std::cerr << "WSAStartup failed.\n";
    }
#endif
}

UDPClient::~UDPClient()
{
#ifdef _WIN32
    WSACleanup();
#endif
}

bool UDPClient::sendPacket(const std::string& targetIP, uint16_t targetPort,
                           const std::string& proxyIP, uint16_t proxyPort,
                           const std::vector<char>& payload)
{
    // Resolve proxy address
    sockaddr_in proxyAddr{};
    proxyAddr.sin_family = AF_INET;
    proxyAddr.sin_port   = htons(proxyPort);
    inet_pton(AF_INET, proxyIP.c_str(), &(proxyAddr.sin_addr));

    // Resolve target address
    sockaddr_in targetAddr{};
    targetAddr.sin_family = AF_INET;
    targetAddr.sin_port   = htons(targetPort);
    inet_pton(AF_INET, targetIP.c_str(), &(targetAddr.sin_addr));

    // Create socket
    SOCKET sock = socket(AF_INET, SOCK_DGRAM, 0);
    if (sock == INVALID_SOCKET) {
        std::cerr << "socket() failed.\n";
        return false;
    }

    // Connect to proxy
    if (connect(sock, reinterpret_cast<sockaddr*>(&proxyAddr), sizeof(proxyAddr)) == SOCKET_ERROR) {
        std::cerr << "connect() failed: " << WSAGetLastError() << std::endl;
        CLOSESOCKET(sock);
        return false;
    }

    // Send data
    int sent = send(sock, payload.data(), static_cast<int>(payload.size()), 0);
    if (sent == SOCKET_ERROR) {
        std::cerr << "send() failed: " << WSAGetLastError() << std::endl;
        CLOSESOCKET(sock);
        return false;
    }

    CLOSESOCKET(sock);
    return true;
}