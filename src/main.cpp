#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cerrno>
#include <cstring>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {

volatile sig_atomic_t stopping = 0;
void stop(int) { stopping = 1; }

struct Config {
    std::string remote;
    unsigned interval = 3;
};

std::string trim(const std::string& value) {
    auto space = [](unsigned char c) { return std::isspace(c); };
    auto begin = std::find_if_not(value.begin(), value.end(), space);
    auto end = std::find_if_not(value.rbegin(), value.rend(), space).base();
    return begin < end ? std::string(begin, end) : std::string{};
}

unsigned parse_interval(const std::string& value) {
    unsigned n = 0;
    for (unsigned char c : value) {
        if (!std::isdigit(c))
            throw std::runtime_error("interval must be an integer from 1 to 10");
        n = n * 10 + c - '0';
        if (n > 10)
            throw std::runtime_error("interval must be an integer from 1 to 10");
    }
    if (n == 0)
        throw std::runtime_error("interval must be an integer from 1 to 10");
    return n;
}

Config read_config(const std::string& path) {
    std::ifstream in(path);
    if (!in) throw std::runtime_error("cannot read " + path);
    Config result;
    bool remote = false, interval = false;
    std::string line;
    unsigned line_number = 0;
    while (std::getline(in, line)) {
        ++line_number;
        line = trim(line);
        if (line.empty() || line[0] == '#') continue;
        auto equals = line.find('=');
        if (equals == std::string::npos)
            throw std::runtime_error("invalid configuration at line " + std::to_string(line_number));
        auto key = trim(line.substr(0, equals));
        auto value = trim(line.substr(equals + 1));
        if (key == "remote" && !remote) {
            result.remote = value;
            remote = true;
        } else if (key == "interval" && !interval) {
            result.interval = parse_interval(value);
            interval = true;
        } else {
            throw std::runtime_error("unknown or duplicate configuration key: " + key);
        }
    }
    if (in.bad()) throw std::runtime_error("error reading " + path);
    if (!remote || result.remote.empty() || result.remote.size() > 253 ||
        std::any_of(result.remote.begin(), result.remote.end(),
                    [](unsigned char c) { return std::isspace(c) || std::iscntrl(c); }))
        throw std::runtime_error("remote must be a hostname or IP address");
    return result;
}

struct CommandResult {
    int status;
    std::string output;
};

CommandResult run_usbip(const std::vector<std::string>& args, bool interruptible = true) {
    int outfd[2], errfd[2];
    if (pipe2(outfd, O_CLOEXEC) < 0)
        throw std::runtime_error(std::string("pipe: ") + std::strerror(errno));
    if (pipe2(errfd, O_CLOEXEC) < 0) {
        close(outfd[0]);
        close(outfd[1]);
        throw std::runtime_error(std::string("pipe: ") + std::strerror(errno));
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(outfd[0]);
        close(outfd[1]);
        close(errfd[0]);
        close(errfd[1]);
        throw std::runtime_error(std::string("fork: ") + std::strerror(errno));
    }
    if (pid == 0) {
        close(outfd[0]);
        close(errfd[0]);
        if (dup2(outfd[1], STDOUT_FILENO) < 0 || dup2(errfd[1], STDERR_FILENO) < 0) _exit(127);
        close(outfd[1]);
        close(errfd[1]);
        setenv("LC_ALL", "C", 1);
        std::vector<char*> argv;
        argv.push_back(const_cast<char*>("usbip"));
        for (const auto& arg : args) argv.push_back(const_cast<char*>(arg.c_str()));
        argv.push_back(nullptr);
        execvp("usbip", argv.data());
        std::cerr << "usbipadm: cannot execute usbip: " << std::strerror(errno) << '\n';
        _exit(127);
    }
    close(outfd[1]);
    close(errfd[1]);
    for (int fd : {outfd[0], errfd[0]}) {
        int flags = fcntl(fd, F_GETFL);
        if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) {
            close(outfd[0]);
            close(errfd[0]);
            kill(pid, SIGKILL);
            while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {}
            throw std::runtime_error("cannot configure usbip output pipe");
        }
    }
    std::string output, errors;
    bool finished = false, out_eof = false, err_eof = false;
    int status = 0;
    auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(15);
    std::string failure;
    while (!finished || !out_eof || !err_eof) {
        if (interruptible && stopping) { failure = "interrupted"; break; }
        if (std::chrono::steady_clock::now() >= deadline) { failure = "usbip command timed out"; break; }
        pollfd pfds[] = {{out_eof ? -1 : outfd[0], POLLIN | POLLHUP, 0},
                         {err_eof ? -1 : errfd[0], POLLIN | POLLHUP, 0}};
        int rc = poll(pfds, 2, 200);
        if (rc < 0 && errno != EINTR) { failure = "poll failed"; break; }
        if (rc > 0) {
            for (int i = 0; i < 2; ++i) {
                if (!pfds[i].revents) continue;
                auto& text = i == 0 ? output : errors;
                auto& eof = i == 0 ? out_eof : err_eof;
                char buffer[4096];
                for (;;) {
                    ssize_t n = read(pfds[i].fd, buffer, sizeof(buffer));
                    if (n > 0) {
                        text.append(buffer, static_cast<std::size_t>(n));
                        if (text.size() > 1024 * 1024) { failure = "usbip output is too large"; break; }
                    } else if (n == 0) {
                        eof = true;
                        break;
                    } else if (errno == EINTR) continue;
                    else if (errno == EAGAIN || errno == EWOULDBLOCK) break;
                    else { failure = "cannot read usbip output"; break; }
                }
                if (!failure.empty()) break;
            }
        }
        if (!failure.empty()) break;
        if (!finished) {
            pid_t result = waitpid(pid, &status, WNOHANG);
            if (result == pid) finished = true;
            else if (result < 0 && errno != EINTR) { failure = "cannot wait for usbip"; break; }
        }
    }
    close(outfd[0]);
    close(errfd[0]);
    std::istringstream error_lines(errors);
    std::string line;
    const std::string no_devices = "usbip: info: no exportable devices found on ";
    while (std::getline(error_lines, line)) {
        if (!args.empty() && args[0] == "list" &&
            line.compare(0, no_devices.size(), no_devices) == 0)
            continue;
        std::cerr << line << '\n';
    }
    if (!failure.empty()) {
        if (!finished) {
            kill(pid, SIGKILL);
            while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
        }
        throw std::runtime_error(failure);
    }
    return {WIFEXITED(status) ? WEXITSTATUS(status) : 128, std::move(output)};
}

std::string product_name(const std::string& description) {
    auto separator = description.find(" : ");
    return trim(separator == std::string::npos ? description : description.substr(separator + 3));
}

struct AvailableDevice {
    std::string busid, product;
};

std::vector<AvailableDevice> parse_devices(const std::string& output) {
    if (trim(output).empty()) return {};
    if (output.find("Exportable USB devices") == std::string::npos)
        throw std::runtime_error("unrecognized usbip list output");
    std::istringstream input(output);
    std::string line;
    std::vector<AvailableDevice> devices;
    std::set<std::string> seen;
    while (std::getline(input, line)) {
        auto colon = line.find(':');
        if (colon == std::string::npos) continue;
        std::string busid = trim(line.substr(0, colon));
        if (busid.empty() || busid.size() >= 32 || !std::isalnum(static_cast<unsigned char>(busid[0])) ||
            !std::all_of(busid.begin(), busid.end(), [](unsigned char c) {
                return std::isalnum(c) || c == '-' || c == '_' || c == '.';
            })) continue;
        if (seen.insert(busid).second)
            devices.push_back({busid, product_name(trim(line.substr(colon + 1)))});
    }
    if (devices.empty()) throw std::runtime_error("no device IDs found in usbip list output");
    return devices;
}

struct ImportedDevice {
    std::string host, port, busid, product, local_port;
};

std::vector<ImportedDevice> parse_imported(const std::string& output) {
    if (output.find("Imported USB devices") == std::string::npos)
        throw std::runtime_error("unrecognized usbip port output");
    std::istringstream input(output);
    std::string line, product, local_port;
    std::vector<ImportedDevice> devices;
    bool in_port = false, identified = false;
    while (std::getline(input, line)) {
        auto text = trim(line);
        if (text.compare(0, 5, "Port ") == 0) {
            if (in_port && !identified)
                throw std::runtime_error("cannot identify an attached USB/IP device");
            auto colon = text.find(':', 5);
            local_port = colon == std::string::npos ? "" : text.substr(5, colon - 5);
            if (local_port.empty() || local_port.size() > 3 ||
                !std::all_of(local_port.begin(), local_port.end(),
                             [](unsigned char c) { return std::isdigit(c); }) ||
                std::stoul(local_port) > 255)
                throw std::runtime_error("invalid local USB/IP port");
            in_port = true;
            identified = false;
            product.clear();
            continue;
        }
        auto marker = line.find("-> usbip://");
        if (marker == std::string::npos) {
            if (in_port && !identified && product.empty() && !text.empty() &&
                text.find("->") == std::string::npos)
                product = product_name(text);
            continue;
        }
        if (!in_port || identified)
            throw std::runtime_error("invalid usbip port output");
        auto address = trim(line.substr(marker + 11));
        auto slash = address.rfind('/');
        auto colon = slash == std::string::npos ? std::string::npos : address.rfind(':', slash);
        if (slash == std::string::npos || colon == std::string::npos ||
            colon == 0 || colon + 1 == slash || slash + 1 == address.size())
            throw std::runtime_error("cannot identify an attached USB/IP device");
        ImportedDevice device{address.substr(0, colon), address.substr(colon + 1, slash - colon - 1),
                              address.substr(slash + 1), product, local_port};
        if (device.host.size() > 2 && device.host.front() == '[' && device.host.back() == ']')
            device.host = device.host.substr(1, device.host.size() - 2);
        if (!std::all_of(device.port.begin(), device.port.end(), [](unsigned char c) { return std::isdigit(c); }) ||
            device.port.size() > 5 || std::stoul(device.port) == 0 || std::stoul(device.port) > 65535 ||
            device.busid.size() >= 32 ||
            !std::isalnum(static_cast<unsigned char>(device.busid.front())) ||
            !std::all_of(device.busid.begin(), device.busid.end(), [](unsigned char c) {
                return std::isalnum(c) || c == '-' || c == '_' || c == '.';
            }))
            throw std::runtime_error("invalid USB/IP connection record");
        devices.push_back(std::move(device));
        identified = true;
    }
    if (in_port && !identified)
        throw std::runtime_error("cannot identify an attached USB/IP device");
    return devices;
}

std::set<std::string> host_addresses(const std::string& host) {
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo* addresses = nullptr;
    int rc = getaddrinfo(host.c_str(), nullptr, &hints, &addresses);
    if (rc != 0) throw std::runtime_error("cannot resolve attached host " + host + ": " + gai_strerror(rc));
    std::set<std::string> result;
    for (auto* address = addresses; address; address = address->ai_next) {
        char numeric[NI_MAXHOST];
        if (getnameinfo(address->ai_addr, address->ai_addrlen, numeric, sizeof(numeric),
                        nullptr, 0, NI_NUMERICHOST) == 0)
            result.insert(numeric);
    }
    freeaddrinfo(addresses);
    if (result.empty()) throw std::runtime_error("cannot resolve attached host " + host);
    return result;
}

bool same_host(std::string first, std::string second) {
    std::transform(first.begin(), first.end(), first.begin(), [](unsigned char c) { return std::tolower(c); });
    std::transform(second.begin(), second.end(), second.begin(), [](unsigned char c) { return std::tolower(c); });
    if (first == second) return true;
    auto a = host_addresses(first);
    auto b = host_addresses(second);
    return std::any_of(a.begin(), a.end(), [&](const auto& address) { return b.count(address) != 0; });
}

struct Tracker {
    struct Owned {
        std::string product, local_port;
    };
    std::string remote;
    std::map<std::string, std::string> attached;
    std::map<std::string, Owned> owned;
    bool initialized = false;
};

void log_device(const char* action, const std::string& remote,
                const std::string& busid, const std::string& product) {
    std::cerr << "usbipadm: " << action << ' ' << remote << '/' << busid;
    if (!product.empty()) std::cerr << ' ' << product;
    std::cerr << '\n';
}

bool scan(const Config& config, Tracker& tracker) {
    if (tracker.remote != config.remote) {
        tracker.remote = config.remote;
        tracker.attached.clear();
        tracker.owned.clear();
        tracker.initialized = false;
    }
    auto port = run_usbip({"port"});
    if (port.status != 0)
        throw std::runtime_error("usbip port failed with exit status " + std::to_string(port.status));
    auto imported = parse_imported(port.output);
    std::map<std::string, std::string> current;
    std::map<std::string, std::string> current_ports;
    for (const auto& device : imported) {
        if (std::stoul(device.port) == 3240 && same_host(device.host, config.remote)) {
            auto product = device.product;
            auto previous = tracker.attached.find(device.busid);
            if (product.empty() && previous != tracker.attached.end())
                product = previous->second;
            current[device.busid] = product;
            current_ports[device.busid] = device.local_port;
        }
    }
    for (auto it = tracker.owned.begin(); it != tracker.owned.end();) {
        auto found = current_ports.find(it->first);
        if (found != current_ports.end() &&
            (it->second.local_port.empty() || it->second.local_port == found->second)) {
            it->second.local_port = found->second;
            ++it;
        } else if (!it->second.local_port.empty()) {
            it = tracker.owned.erase(it);
        } else {
            ++it;
        }
    }
    if (!tracker.initialized) {
        for (const auto& device : current)
            log_device("attached", config.remote, device.first, device.second);
    } else {
        for (const auto& device : tracker.attached)
            if (!current.count(device.first))
                log_device("detached", config.remote, device.first, device.second);
    }
    tracker.attached = current;
    tracker.initialized = true;

    auto list = run_usbip({"list", "--remote=" + config.remote});
    if (list.status != 0)
        throw std::runtime_error("usbip list failed with exit status " + std::to_string(list.status));
    auto available = parse_devices(list.output);
    bool success = true;
    for (const auto& device : available) {
        if (stopping) break;
        const auto& busid = device.busid;
        try {
            if (tracker.attached.count(busid)) continue;
            auto result = run_usbip({"attach", "--remote=" + config.remote, "--busid=" + busid}, false);
            if (result.status != 0) {
                success = false;
                std::cerr << "usbipadm: attach " << busid << " failed with exit status "
                          << result.status << '\n';
            } else {
                log_device("attached", config.remote, busid, device.product);
                tracker.attached[busid] = device.product;
                tracker.owned[busid] = {device.product, ""};
            }
        } catch (const std::exception& e) {
            success = false;
            std::cerr << "usbipadm: attach " << busid << ": " << e.what() << '\n';
        }
    }
    return success && !stopping;
}

bool detach_owned(const Config& config, Tracker& tracker) {
    if (tracker.owned.empty()) return true;
    bool success = true;
    try {
        std::vector<ImportedDevice> imported;
        for (unsigned attempt = 0; attempt < 10; ++attempt) {
            auto port = run_usbip({"port"}, false);
            if (port.status != 0)
                throw std::runtime_error("usbip port failed with exit status " + std::to_string(port.status));
            imported = parse_imported(port.output);
            bool pending = std::any_of(tracker.owned.begin(), tracker.owned.end(), [&](const auto& owned) {
                if (!owned.second.local_port.empty()) return false;
                return std::none_of(imported.begin(), imported.end(), [&](const auto& device) {
                    return device.busid == owned.first && std::stoul(device.port) == 3240 &&
                           same_host(device.host, config.remote);
                });
            });
            if (!pending || attempt == 9) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
        }
        std::set<std::string> found;
        for (const auto& device : imported) {
            auto owned = tracker.owned.find(device.busid);
            if (owned == tracker.owned.end() || std::stoul(device.port) != 3240 ||
                !same_host(device.host, config.remote) ||
                (!owned->second.local_port.empty() && owned->second.local_port != device.local_port))
                continue;
            found.insert(device.busid);
            try {
                auto result = run_usbip({"detach", "--port=" + device.local_port}, false);
                if (result.status != 0)
                    throw std::runtime_error("usbip detach failed with exit status " + std::to_string(result.status));
                log_device("detached", config.remote, device.busid, owned->second.product);
            } catch (const std::exception& e) {
                success = false;
                std::cerr << "usbipadm: detach " << device.busid << ": " << e.what() << '\n';
            }
        }
        for (const auto& owned : tracker.owned) {
            if (owned.second.local_port.empty() && !found.count(owned.first)) {
                success = false;
                std::cerr << "usbipadm: cannot find attached port for " << config.remote
                          << '/' << owned.first << " during shutdown\n";
            }
        }
    } catch (const std::exception& e) {
        success = false;
        std::cerr << "usbipadm: shutdown cleanup: " << e.what() << '\n';
    }
    return success;
}

}

int main(int argc, char** argv) {
    std::string config_path = "/etc/usbipadm.conf";
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--help") {
            std::cout << "Usage: usbipadm [--config FILE]\n";
            return 0;
        }
        if (arg == "--config" && i + 1 < argc) config_path = argv[++i];
        else {
            std::cerr << "usbipadm: invalid option or missing value: " << arg << '\n';
            return 1;
        }
    }
    signal(SIGINT, stop);
    signal(SIGTERM, stop);
    try {
        const auto config = read_config(config_path);
        Tracker tracker;
        while (!stopping) {
            try {
                scan(config, tracker);
            } catch (const std::exception& e) {
                if (!stopping) std::cerr << "usbipadm: " << e.what() << '\n';
            }
            for (unsigned i = 0; i < config.interval * 10 && !stopping; ++i)
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        if (!detach_owned(config, tracker)) return 1;
    } catch (const std::exception& e) {
        if (!stopping) std::cerr << "usbipadm: " << e.what() << '\n';
        return 1;
    }
    return 0;
}
