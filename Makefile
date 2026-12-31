CC	:= g++
INCDIRS	:=
LIBDIRS	:=
LIBS	:= -lcsdr++ -lfftw3f
CFLAGS	:= -O3 $(INCDIRS)
OBJECTS	:= cw-skimmer.o rtty-skimmer.o bufmodule.o

# make native ARCH=native for -march=native.
ARCHFLAG := $(if $(ARCH),-march=$(ARCH))

# GCC 13+ no longer links crtfastmath.o into -ffast-math shared libs; it sets FTZ/DAZ (cdub89/SparkGap#17).
FASTMATH_CRT := $(wildcard $(shell gcc -print-file-name=crtfastmath.o))

# libbmorse can't be rebuilt here (missing morse-wip headers).
NATIVE_LIBS := libhpsdr_fast.so libitila.so libitila_dsp.so libitila_scanner.so \
               librtty.so libuhsdr_cw.so libcw_engine.so libpfb_scanner.so libitila2.so \
               libitila2_scanner.so libitila3_scanner.so librtp_fast.so

all: native libcw_dispatcher.so

native: $(NATIVE_LIBS)

# Needs libcsdr++.
csdr: csdr-cwskimmer csdr-rttyskimmer

libhpsdr_fast.so: hpsdr_fast.c
	gcc -shared -O2 -fPIC -pthread $(ARCHFLAG) -o $@ hpsdr_fast.c

# radiod's RTP received in C, off Python's lock (rtp_receiver.py uses it when built; rtp_c_reader: false turns it off)
librtp_fast.so: rtp_fast.c
	gcc -shared -O2 -fPIC -pthread -o $@ rtp_fast.c

libitila.so: itila_core.c fb_core.c itila.h
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC \
	    -o $@ itila_core.c fb_core.c -lm $(FASTMATH_CRT)

libitila2.so: itila2_core.c fb_core.c itila.h
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC -pthread \
	    -o $@ itila2_core.c fb_core.c -lm $(FASTMATH_CRT)

libitila_dsp.so: itila_dsp.c itila_dsp.h
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC \
	    -o $@ itila_dsp.c -lm $(FASTMATH_CRT)

libitila_scanner.so: itila_scanner.c itila_scanner.h itila_fir_coeffs.h
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC -pthread \
	    -o $@ itila_scanner.c -lm $(FASTMATH_CRT)

libitila2_scanner.so: itila2_scanner.c itila_scanner.h itila_fir_coeffs.h
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC -pthread \
	    -o $@ itila2_scanner.c -lm $(FASTMATH_CRT)

# itila3 (optional; docs/ITILA3.md): isolated streaming coherent Bayesian CW scanner & decoder.
# Leaves libitila2_scanner.so untouched.
libitila3_scanner.so: itila3_scanner.c sg_itila3.c sg_itila3.h itila_scanner.h itila_fir_coeffs.h
	gcc -O3 $(ARCHFLAG) -ffast-math -fno-finite-math-only -shared -fPIC -pthread \
	    -o $@ itila3_scanner.c sg_itila3.c -lm -lpthread $(FASTMATH_CRT)

.PHONY: itila3
itila3: libitila3_scanner.so

# DeepCW (optional; docs/DEEPCW.md): the scanner rebuilt with DeepCW channels. Needs gcc and glib's
# development files (pkg-config gio-2.0; Debian/Ubuntu: libglib2.0-dev). `make native` stays without it;
# `make dcw4` after it replaces libitila2_scanner.so with the DeepCW build. The network's files in dcw4/ are
# IonoSpotter's, built with its flags: -ffp-contract=off so the front end rounds as the original model does.
DCW4_CFLAGS := $(shell pkg-config --cflags gio-2.0 2>/dev/null)
DCW4_LIBS := $(shell pkg-config --libs gio-2.0 2>/dev/null)
DCW4_X86 := $(filter x86_64,$(shell uname -m))
DCW4_OBJS := dcw4/dcw4_kernel.o dcw4/dcw4_enc_sse.o dcw4/dcw4_enc_generic.o dcw4/dcw4_enc_avx2.o \
             dcw4/dcw4_enc_avx512.o dcw4/dcw4_stitch.o dcw4/sg_dcw4.o
# AVX-512 (IonoSpotter's 16-lane encoder, the same bits as AVX2's): compiled where the compiler takes the flags,
# run only where the CPU has them (dcw4_kernel.c picks at start); elsewhere the file builds as stubs.
DCW4_AVX512 := -mavx512f -mavx512dq -mavx512vl -mavx2 -mfma
DCW4_AVX512_OK := $(if $(DCW4_X86),$(shell echo 'int x;' | gcc $(DCW4_AVX512) -x c -c -o /dev/null - 2>/dev/null && echo y))

dcw4/dcw4_kernel.o dcw4/dcw4_enc_sse.o dcw4/dcw4_enc_generic.o: dcw4/%.o: dcw4/%.c
	gcc -std=c11 -O2 -fPIC -ffp-contract=off $(DCW4_CFLAGS) -c -o $@ $<

dcw4/dcw4_enc_avx2.o: dcw4/dcw4_enc_avx2.c
	gcc -std=c11 -O2 -fPIC $(if $(DCW4_X86),-mavx2 -mfma) $(DCW4_CFLAGS) -c -o $@ $<

dcw4/dcw4_stitch.o dcw4/sg_dcw4.o: dcw4/%.o: dcw4/%.c
	gcc -std=c11 -O2 -fPIC $(DCW4_CFLAGS) -c -o $@ $<

dcw4/dcw4_enc_avx512.o: dcw4/dcw4_enc_avx512.c dcw4/conformer16.inc dcw4/nn_v16_avx512.h
	gcc -std=c11 -O2 -fPIC -ffp-contract=off $(if $(DCW4_AVX512_OK),$(DCW4_AVX512)) $(DCW4_CFLAGS) -c -o $@ $<

# `make dcw4-isa-test`: the network on every instruction set this CPU runs, AVX-512 checked against AVX2 bit for bit
# (dcw4/sg_dcw4_isa_test.c; `./dcw4_isa_test dcw4/deepcw-v4-narrow.bin`).
dcw4_isa_test: dcw4/sg_dcw4_isa_test.c dcw4/dcw4_kernel.o dcw4/dcw4_enc_sse.o dcw4/dcw4_enc_generic.o \
               dcw4/dcw4_enc_avx2.o dcw4/dcw4_enc_avx512.o
	@pkg-config --exists gio-2.0 || { echo "make dcw4 needs glib's development files (libglib2.0-dev)"; exit 1; }
	@pkg-config --atleast-version=2.72 gio-2.0 || { echo "make dcw4 needs glib 2.72 or later (g_aligned_alloc; found $$(pkg-config --modversion gio-2.0)): Ubuntu 22.04, Debian 12 or newer"; exit 1; }
	gcc -std=c11 -O2 $(DCW4_CFLAGS) -Idcw4 -o $@ $^ $(DCW4_LIBS) -lm

.PHONY: dcw4-isa-test
dcw4-isa-test: dcw4_isa_test

.PHONY: dcw4
dcw4: $(DCW4_OBJS) itila2_scanner.c itila_scanner.h itila_fir_coeffs.h
	@pkg-config --exists gio-2.0 || { echo "make dcw4 needs glib's development files (libglib2.0-dev)"; exit 1; }
	@pkg-config --atleast-version=2.72 gio-2.0 || { echo "make dcw4 needs glib 2.72 or later (g_aligned_alloc; found $$(pkg-config --modversion gio-2.0)): Ubuntu 22.04, Debian 12 or newer"; exit 1; }
	gcc -O3 $(ARCHFLAG) -ffast-math -shared -fPIC -pthread -DSG_DCW4 \
	    -o libitila2_scanner.so itila2_scanner.c $(DCW4_OBJS) -lm $(DCW4_LIBS) $(FASTMATH_CRT)

# `make callev`: IonoSpotter's evidence extractor (callev/, vendored unchanged but for sg_*.c; callev/VENDOR.md) as
# libsg_callev.so, for cw_decoder chorus's check on DeepCW's own spots (deepcw_callev). Needs glib's development files.
CALLEV_SRCS := callev/callev.c callev/callsign.c callev/dcw4_callread.c callev/sg_drtty_stub.c callev/sg_callev.c
.PHONY: callev
callev: libsg_callev.so
libsg_callev.so: $(CALLEV_SRCS) callev/callev.h callev/callsign.h callev/dcw4_callread.h callev/drtty_kws.h dcw4/dcw4_kernel.h
	@pkg-config --exists glib-2.0 || { echo "make callev needs glib's development files (libglib2.0-dev)"; exit 1; }
	gcc -O2 -std=gnu11 -ffp-contract=off -shared -fPIC -pthread -Icallev -Idcw4 -o $@ $(CALLEV_SRCS) \
	    $$(pkg-config --cflags --libs glib-2.0) -lm

librtty.so: rtty_core.c frtty.c
	gcc -shared -O2 -fPIC -pthread $(ARCHFLAG) -o $@ rtty_core.c frtty.c -lm

# No recorded recipe for these two; -O2 is a guess.
libuhsdr_cw.so: uhsdr_cw_lib.cpp uhsdr_cw_lib.h uhsdr_cw.h uhsdr_shim.h
	$(CC) -O2 -shared -fPIC $(ARCHFLAG) -o $@ uhsdr_cw_lib.cpp -I. -lm

libcw_engine.so: cw_engine.cpp cw_engine.h uhsdr_cw_lib.h libbmorse.h libuhsdr_cw.so
	$(CC) -O2 -shared -fPIC $(ARCHFLAG) -o $@ cw_engine.cpp -I. \
	    -L. -Wl,-rpath,'$$ORIGIN' -luhsdr_cw -lm

csdr-cwskimmer: cw-skimmer.o bufmodule.o
	$(CC) $(CFLAGS) -o $@ $^ $(LIBDIRS) $(LIBS)

csdr-rttyskimmer: rtty-skimmer.o bufmodule.o
	$(CC) $(CFLAGS) -o $@ $^ $(LIBDIRS) $(LIBS)

# Parallel CW decoder dispatcher (uhsdr + bmorse fan-out via OpenMP, PFB inside).
libcw_dispatcher.so: cw_dispatcher.cpp cw_dispatcher.h cw_pfb.cpp cw_pfb.h uhsdr_cw_lib.cpp uhsdr_cw_lib.h uhsdr_shim.h libbmorse.h libbmorse.so
	$(CC) -O3 -fPIC -fopenmp -shared -o $@ cw_dispatcher.cpp cw_pfb.cpp uhsdr_cw_lib.cpp -I. -L. -Wl,-rpath,'$$ORIGIN' -lbmorse -lfftw3f -lm

# PFB-backed band scanner — drop-in replacement for libitila_scanner.so when
# use_pfb_scanner: true is set.  Replaces per-bin NCO+FIR with a shared PFB.
libpfb_scanner.so: pfb_scanner.c pfb_scanner.h cw_pfb.cpp cw_pfb.h
	$(CC) -O3 $(ARCHFLAG) -ffast-math -shared -fPIC \
	    -o $@ pfb_scanner.c cw_pfb.cpp -lfftw3f -lm $(FASTMATH_CRT)

cw_dispatcher_test: cw_dispatcher_test.cpp cw_dispatcher.h libcw_dispatcher.so
	$(CC) -O2 -Wall -o $@ cw_dispatcher_test.cpp -L. -lcw_dispatcher -fopenmp

cw_dispatcher_pfb_test: cw_dispatcher_pfb_test.cpp cw_dispatcher.h libcw_dispatcher.so
	$(CC) -O2 -Wall -o $@ cw_dispatcher_pfb_test.cpp -L. -lcw_dispatcher -fopenmp

dispatcher-test: cw_dispatcher_test cw_dispatcher_pfb_test
	LD_LIBRARY_PATH=. ./cw_dispatcher_test
	@echo
	LD_LIBRARY_PATH=. ./cw_dispatcher_pfb_test

# FT8: decode_ft8 from Karlis Goba's ft8_lib (MIT), fetched and built beside sparkgap.py.
# sparkgap finds it there; config ft8_decoder points elsewhere.
# Pinned to the commit tested here: SparkGap parses decode_ft8's output, so a fresh build
# should not pick up a later upstream change.
FT8_LIB_URL ?= https://github.com/kgoba/ft8_lib
FT8_LIB_REF ?= 9fec6ca
ft8: ft8_lib/decode_ft8

ft8_lib/decode_ft8:
	test -d ft8_lib || git clone $(FT8_LIB_URL) ft8_lib
	git -C ft8_lib checkout -q $(FT8_LIB_REF)
	$(MAKE) -C ft8_lib decode_ft8

clean:
	rm -f $(OBJECTS) csdr-cwskimmer csdr-rttyskimmer \
	      libcw_dispatcher.so \
	      cw_dispatcher_test cw_dispatcher_pfb_test dcw4_isa_test $(DCW4_OBJS)

# Committed .so files can look newer than their sources; always rebuild.
.PHONY: all native csdr clean dispatcher-test $(NATIVE_LIBS)
