# secure_lora
Secure LoRa Wireless Message Transmission System

<div align="center"><img src="images/isometric.jpg" width="500"></div>

Two nodes exchange short messages and small files over LoRa (433 MHz). Each node is an STM32F042 board with a Ra-02 (SX1278) radio, connected to a PC over USB. A key exchange (X25519, mixed with a pre-shared key) gives each session its own AES-128-GCM key. A command-line program on the PC drives the node.

## Hardware
A node is an STM32F042 development board and a Ra-02 SX1278 module.

<div align="center"><img src="images/schematic.png" width="500"></div>

Pin assignments are in [docs/pinout.png](docs/pinout.png). The board shows up on the PC as a USB serial device (CDC), `/dev/ttyACM*` on Linux.

## Repository layout

| Path | Contents |
| --- | --- |
| `src/firmware/` | STM32 firmware (Makefile project). `services/` holds crypto, radio, serial protocol and session code; `Drivers/` the SX1278 driver and timing. |
| `src/cli/cli.py` | PC command-line program. |
| `src/keygen/` | Host tool that makes the 16-byte pre-shared key `aes_key.bin`. |
| `tests/` | Host tests: C (crypto, entropy health, frames) and Python (CLI). See [tests/README.md](tests/README.md). |
| `docs/` | Report, datasheets, pinout. |
| `src/models/` | Enclosure CAD files. |

## Build

Needs `arm-none-eabi-gcc` (with newlib-nano) and `make`.

```sh
cd src/firmware
make -j4
```

The output is `src/firmware/build/secure_lora.{elf,hex,bin}` and a size summary. Use `make BUILD_DIR=/some/dir` to build elsewhere. `make clean` removes the build directory.

## Flash

Connect an ST-Link to the board's SWD pins and install `stlink-tools` (`st-flash`), then:

```sh
cd src/firmware
make flash        # runs: st-flash write build/secure_lora.bin 0x08000000
```

Flash both boards. Both must be flashed with the same firmware.

## Make the pre-shared key

Both nodes must use the same 16-byte key file. The keygen uses the CPU's `RDSEED` instruction (x86-64 Linux) to seed an AES CTR_DRBG:

```sh
cd src/keygen
gcc -O2 -mrdseed -o keygen main.c aes.c ctr_drbg.c trng.c
./keygen                 # writes ./aes_key.bin
```

Copy the same `aes_key.bin` to both PCs over a trusted channel. It is in `.gitignore`: never commit it.

## Run

```sh
pip install -r requirements.txt
python3 src/cli/cli.py
```

Plug in a board, then in the CLI:

```
> /devices                    list USB serial devices
> /connect /dev/ttyACM0
> /keyex                      start a key exchange (uses ./aes_key.bin; or /keyex path/to/key)
> /status                     wait until it reports SECURE
> hello                       any text without a leading / is sent as a message
> /sendfile photo.jpg         send a file (up to 64 KB, name up to 22 bytes)
```

Do the same on the other PC (or in a second terminal) with the other board, and run `/keyex` on both. A received file is saved in the current directory as `received_<name>`. The CLI re-keys by itself when a key is close to its message limit.

| Command | Meaning |
| --- | --- |
| `/devices` | List serial devices |
| `/connect <port>` / `/disconnect` | Open / close the serial port |
| `/keyex [psk file]` | Start a key exchange |
| `/rekey [psk file]` | Make a new session key |
| `/sendfile <path>` | Send a file |
| `/status` | Show the node state (INIT, NO_SESSION, KEY_EXCHANGE, SECURE, FAULT) |
| `/reset` | Leave the FAULT state |
| `/clear`, `/help`, `/exit` | Terminal helpers |

On Linux you may need to be in the `dialout` group to open `/dev/ttyACM0`.

## Test

None of these need a board.

```sh
sh tests/run-host-tests.sh              # C: AES, GCM, X25519, KDF, key confirmation, RNG, entropy health, packet/USB frames
SANITIZE=1 sh tests/run-host-tests.sh   # same, with ASan and UBSan
python3 -m unittest tests.test_cli -v   # Python: CLI frame parser, file transfer, commands
```

The C suite needs a C compiler as `cc` (or set `CC`). The Python tests use only the standard library plus the CLI's own dependencies (`pyserial`, `prompt_toolkit`). What each test checks, and where the vectors come from, is in [tests/README.md](tests/README.md).

### Hardware measurements
Range (RSSI against distance), supply current, CPU load and the entropy source samples need the boards and are not part of the automated tests. The results and method are in the final report, section "Bench measurements added after the demonstration" ([docs/final_report.tex](docs/final_report.tex)).

## Docs
The final report source is [docs/final_report.tex](docs/final_report.tex). Datasheets for the MCU and the SX1278 are in `docs/`.
