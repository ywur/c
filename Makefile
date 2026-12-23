# EasyAntiCheat Emulator – root level Makefile
# ------------------------------------------------
# Compile all .cpp files in src/ into a single executable named ddos.
# Place this file in ~/c3/ and run `make` from that directory.
#
# Usage:
#   $ make          # build only
#   $ ./src/run.sh  # build & run in one step

# Compiler and linker options
CXX        := g++
CXXFLAGS   := -Wall -Wextra -O2 -std=c++17 -I src
LDFLAGS    := -lpthread

# Source files in src/
SRCS       := src/*.cpp
OBJS       := $(SRCS:.cpp=.o)

# Default target
all: ddos

# Link the object files into the executable
ddos: $(OBJS)
	$(CXX) $(CXXFLAGS) -o ddos $(OBJS) $(LDFLAGS)

# Compile each source file into an object file
%.o: %.cpp
	$(CXX) $(CXXFLAGS) -c $< -o $@

# Clean up object files and the executable
clean:
	rm -f $(OBJS) ddos