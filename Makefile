ROOT_PATH=.
include $(ROOT_PATH)/build/shared.mk

DPDK_PATH = dpdk
CHECKFLAGS = -D__CHECKER__ -Waddress-space
CFLAGS += -MMD

ifneq ($(TCP_RX_STATS),)
CFLAGS += -DTCP_RX_STATS
endif

# libbase.a - the base library
base_src = $(wildcard base/*.c)
base_asm = $(wildcard base/*.S)
base_obj = $(base_src:.c=.o) $(base_asm:.S=.o)

#libnet.a - a packet/networking utility library
net_src = $(wildcard net/*.c)
net_obj = $(net_src:.c=.o)

# iokernel - a soft-NIC service
afxdp_src = iokernel/afxdp.c iokernel/afxdp_stub.c
iokernel_src = $(filter-out $(afxdp_src), \
	$(wildcard iokernel/*.c) $(wildcard iokernel/directpath/*.c))
ifeq ($(CONFIG_AF_XDP),y)
iokernel_src += iokernel/afxdp.c
iokernel_asm = iokernel/afxdp_steer_obj.S
else
iokernel_src += iokernel/afxdp_stub.c
endif
iokernel_obj = $(iokernel_src:.c=.o) $(iokernel_asm:.S=.o)

# runtime - a user-level threading and networking library
runtime_src = $(wildcard runtime/*.c) $(wildcard runtime/net/*.c)
runtime_src += $(wildcard runtime/net/directpath/*.c)
runtime_src += $(wildcard runtime/net/directpath/mlx5/*.c)
runtime_src += $(wildcard runtime/rpc/*.c)
runtime_asm = $(wildcard runtime/*.S)
runtime_obj = $(runtime_src:.c=.o) $(runtime_asm:.S=.o)

# test cases
test_src = $(wildcard tests/*.c)
test_obj = $(test_src:.c=.o)
test_targets = $(basename $(test_src))

# pcm lib
PCM_DEPS = $(ROOT_PATH)/deps/pcm/build/src/libpcm.a
PCM_LIBS = -lm -lstdc++

# dpdk libs
DPDK_LIBS=$(shell PKG_CONFIG_PATH=$(PKG_CONFIG_PATH) pkg-config --libs --static libdpdk)

# AF_XDP backend libs (libbpf too: the bpfhash option loads its own program)
ifeq ($(CONFIG_AF_XDP),y)
AF_XDP_LIBS = $(shell PKG_CONFIG_PATH=$(PKG_CONFIG_PATH) pkg-config --libs libxdp libbpf)
$(iokernel_obj): INC += $(shell PKG_CONFIG_PATH=$(PKG_CONFIG_PATH) pkg-config --cflags libxdp libbpf)

# the XDP steering program for the bpfhash option, embedded in iokerneld
AFXDP_BPF_OBJ = iokernel/bpf/afxdp_steer.bpf.o
BPF_CLANG ?= clang
BPF_CFLAGS = -O2 -g -Wall -target bpf -I$(ROOT_PATH)/inc \
	-I/usr/include/$(shell uname -m)-linux-gnu \
	$(shell PKG_CONFIG_PATH=$(PKG_CONFIG_PATH) pkg-config --cflags libbpf)

endif

# must be first
all: libbase.a libnet.a libruntime.a iokerneld $(test_targets) shim

$(iokernel_obj): INC += -I$(DPDK_PATH)/build/include

# additional libs for running with Mellanox NICs
$(iokernel_obj): INC += $(MLX5_INC)

libbase.a: $(base_obj)
	$(AR) rcs $@ $^

libnet.a: $(net_obj)
	$(AR) rcs $@ $^

libruntime.a: $(runtime_obj)
	$(AR) rcs $@ $^

iokerneld: $(iokernel_obj) libbase.a libnet.a base/base.ld $(PCM_DEPS)
	$(LD) $(LDFLAGS) -o $@ $(iokernel_obj) libbase.a libnet.a $(DPDK_LIBS) $(AF_XDP_LIBS) \
	$(PCM_DEPS) $(PCM_LIBS) -lpthread -lnuma -ldl

$(test_targets): $(test_obj) libbase.a libruntime.a libnet.a base/base.ld
	$(LD) $(FLAGS) $(LDFLAGS) -o $@ $@.o $(RUNTIME_LIBS)

shim:
	$(MAKE) -C shim/

.PHONY: shim

# AF_XDP steering program (bpfhash option)
ifeq ($(CONFIG_AF_XDP),y)
$(AFXDP_BPF_OBJ): iokernel/bpf/afxdp_steer.bpf.c inc/iokernel/afxdp_meta.h \
		  build/config Makefile
	$(BPF_CLANG) $(BPF_CFLAGS) -c $< -o $@

iokernel/afxdp_steer_obj.o: $(AFXDP_BPF_OBJ)
endif

# general build rules for all targets
src = $(base_src) $(net_src) $(runtime_src) $(iokernel_src) $(test_src)
asm = $(runtime_asm) $(base_asm) $(iokernel_asm)
obj = $(src:.c=.o) $(asm:.S=.o)
dep = $(obj:.o=.d)

$(obj): build/config Makefile build/shared.mk

ifneq ($(MAKECMDGOALS),clean)
-include $(dep)   # include all dep files in the makefile
endif

%.o: %.c
	$(CC) $(CFLAGS) -c $< -o $@
%.o: %.S
	$(CC) $(CFLAGS) -c $< -o $@

# prints sparse checker tool output
sparse: $(src)
	$(foreach f,$^,$(SPARSE) $(filter-out -std=gnu11, $(CFLAGS)) $(CHECKFLAGS) $(f);)

.PHONY: submodules
submodules:
	$(ROOT_PATH)/build/init_submodules.sh

.PHONY: submodules-clean
submodules-clean:
	$(ROOT_PATH)/build/init_submodules.sh clean

.PHONY: clean
clean:
	rm -f $(obj) $(dep) libbase.a libnet.a libruntime.a \
	$(afxdp_src:.c=.o) $(afxdp_src:.c=.d) iokernel/afxdp_steer_obj.o \
	iokernel/afxdp_steer_obj.d iokernel/bpf/afxdp_steer.bpf.o \
	iokerneld $(test_targets)
	$(MAKE) -C shim/ clean
