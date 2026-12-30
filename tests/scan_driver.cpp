#define main usbipadm_application_main
#include "../src/main.cpp"
#undef main

int main(int argc, char** argv) {
    if (argc != 2) return 1;
    try {
        Tracker tracker;
        return scan(read_config(argv[1]), tracker) ? 0 : 1;
    } catch (const std::exception& e) {
        std::cerr << "usbipadm: " << e.what() << '\n';
        return 1;
    }
}
