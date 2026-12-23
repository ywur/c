#pragma once
#include "eos_connect.h"
#include <string>
#include <vector>
#include <cstdint>

/**
 * UDP client used by the EasyAntiCheat emulator.
 * Handles sending packets through a proxy to a target.
 */
class UDPClient {
public:
    explicit UDPClient(EOS_HConnect connectHandle);
    ~UDPClient();
    bool sendPacket(const std::string& targetIP, uint16_t targetPort,
                    const std::string& proxyIP, uint16_t proxyPort,
                    const std::vector<char>& payload);
private:
    EOS_HConnect m_handle;
};