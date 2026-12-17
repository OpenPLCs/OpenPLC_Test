"""Hardware configuration: bootloader / fixture firmware vs board package.

Part of case P2 (tools/check_mirror_sync.py calls check()). The bootloader and
the fixture firmware ($BOOT: Core/Src, IAPServer, LWIP, USB_DEVICE, TestCase)
are the reference: their setup was measured on the boards. The board package
($CORE_LIVE) has to set the chip up the same way, row by row, unless a
difference is listed in ALLOWED below with the reason it has to stay.

Each row pulls a set of key -> value pairs out of both sides' sources and
compares them key by key:

  same value                      OK
  different, listed in ALLOWED    allowed; printed with its reason at the end
  different, not listed           DIFF (red)
  listed in ALLOWED but the same  STALE (red): the allowance is no longer
                                  needed, delete it so the list stays true

A row whose source file or anchor cannot be found is a SKIP and named.
The SDRAM timings are additionally checked against the AS4C32M16SB datasheet
at the SDRAM clock each side's clock tree gives.

The table this implements, with the before/after of 2026-12-17:
$PROD/docs/repo/ARCHITECTURE.md mirror 24 and $PROD/docs/hardware/HARDWARE-FACTS.md.
"""

import re
from pathlib import Path

from common import Ok, Warn, Fail, Section, read_text

# --------------------------------------------------------------------------
# Allowed differences: (row, key) -> reason. The reason is printed at the end
# of every run. Add one only with a reason that makes the difference
# necessary, not merely harmless.
# --------------------------------------------------------------------------
_APP_ONLY_CLK = ("only the application clocks this peripheral; the bootloader and "
                 "the fixture firmware never use it, so there is no reference value")
_NVIC = ("the two images run different drivers and interrupt sets, and nothing crosses "
         "the jump (the bootloader disables and clears every NVIC line first), so "
         "priorities only have to be consistent within each image")
_LWIP_APP = ("the application stack has protocols the bootloader does not "
             "(DNS, IGMP for KNX IP routing, more UDP users, keepalive, sockets-style "
             "timeouts); the option sizes those, it does not change the Ethernet path")

ALLOWED = {
    # kernel clocks
    ("kernel clocks", "Qspi"): _APP_ONLY_CLK,
    ("kernel clocks", "Lpuart1"): _APP_ONLY_CLK,
    ("kernel clocks", "Usart16"): _APP_ONLY_CLK,
    ("kernel clocks", "I2c123"): _APP_ONLY_CLK,
    ("kernel clocks", "Spi123"): _APP_ONLY_CLK + " (per_ck: PLL1Q is 400 MHz, PLL2 belongs to SDMMC)",
    ("kernel clocks", "Spi45"): _APP_ONLY_CLK,
    ("kernel clocks", "Spi6"): _APP_ONLY_CLK,
    # HAL configuration
    ("HAL configuration", "TICK_INT_PRIORITY"):
        "STM32duino keeps the tick at the highest priority because its drivers wait on "
        "HAL_GetTick() inside interrupt callbacks; the bootloader's tick (TIM6) is the "
        "lowest and nothing there waits in an ISR. " + _NVIC,
    # caches
    ("MPU, caches, fault vectors", "dcache_ram_init"):
        "the bootloader initialises the D-cache RAMs once after power-on (they come up "
        "random); the jump does not reset them, so the application inherits initialised RAMs",
    # USB
    ("USB device", "product_string"):
        "tells the bootloader and the sketch apart in the PC's device list; no tool "
        "reads it (PortTool and IAPTool pick the board by its serial number)",
    ("USB device", "irq_priority"): _NVIC,
    ("USB device", "fifo"):
        "STM32duino sizes the USB FIFOs from its own endpoint table (CDC + IAP mode "
        "on one interface set); the bootloader's are CubeMX's for CDC only",
    # Ethernet
    ("Ethernet", "eth_irq"):
        "the application flags received frames from the ETH interrupt so yield() only "
        "polls lwIP when a frame is waiting; the bootloader's superloop polls every pass",
    # lwIP
    ("lwIP options", "LWIP_DNS"): _LWIP_APP,
    ("lwIP options", "LWIP_IGMP"): _LWIP_APP,
    ("lwIP options", "LWIP_MULTICAST_TX_OPTIONS"): _LWIP_APP,
    ("lwIP options", "MEMP_NUM_UDP_PCB"): _LWIP_APP,
    ("lwIP options", "MEMP_NUM_SYS_TIMEOUT"): _LWIP_APP,
    ("lwIP options", "LWIP_TCP_KEEPALIVE"): _LWIP_APP,
    ("lwIP options", "LWIP_RANDOMIZE_INITIAL_LOCAL_PORTS"):
        "the application opens outgoing connections (DNS, KNX IP, a sketch's TCP "
        "client) whose source ports must not repeat after a reset; the bootloader only listens",
    ("lwIP options", "LWIP_DHCP_CHECK_LINK_UP"):
        "the application starts DHCP before the cable may be in; this makes it wait for "
        "the link. The bootloader starts DHCP from its link callback instead",
    ("lwIP options", "LWIP_SO_RCVTIMEO"): "socket API option; neither image compiles sockets",
    ("lwIP options", "LWIP_SO_SNDTIMEO"): "socket API option; neither image compiles sockets",
    ("lwIP options", "LWIP_SO_RCVRCVTIMEO_NONSTANDARD"): "socket API option; neither image compiles sockets",
    ("lwIP options", "LWIP_SO_SNDRCVTIMEO_NONSTANDARD"): "socket API option; neither image compiles sockets",
    ("lwIP options", "RECV_BUFSIZE_DEFAULT"): "netconn/socket option; neither image compiles netconn or sockets",
    ("lwIP options", "DEFAULT_RAW_RECVMBOX_SIZE"): "netconn option; neither image compiles netconn",
    ("lwIP options", "CHECKSUM_GEN_ICMP6"): "IPv6 is off in both images (LWIP_IPV6 0): no ICMPv6 checksum is ever made",
    ("lwIP options", "CHECKSUM_CHECK_ICMP6"): "IPv6 is off in both images (LWIP_IPV6 0): no ICMPv6 checksum is ever checked",
    ("lwIP options", "PBUF_POOL_BUFSIZE"):
        "sizes PBUF_POOL buffers, and both images have PBUF_POOL_SIZE 0 (decision 254)",
    ("lwIP options", "ETHERNET_RMII_MODE_CONFIGURATION"):
        "not an lwIP option: an STM32duino leftover nothing in the board package reads",
    ("lwIP options", "HTTPD_USE_CUSTOM_FSDATA"): "lwIP httpd app option; httpd is compiled in neither image",
    ("lwIP options", "LWIP_HTTPD_CGI"): "lwIP httpd app option; httpd is compiled in neither image",
    ("lwIP options", "LWIP_HTTPD_SSI"): "lwIP httpd app option; httpd is compiled in neither image",
    ("lwIP options", "LWIP_NOASSERT"):
        "lwIP's internal asserts: the bootloader's arch prints and stops on one; in a "
        "running PLC program STM32duino's build leaves them out (its upstream default)",
    ("lwIP options", "LWIP_PROVIDE_ERRNO"):
        "build-environment switch (whether lwIP defines its own errno values); no effect on the stack's behaviour",
    ("lwIP options", "WITH_RTOS"): "CubeMX-only switch, lwIP itself never reads it",
    ("lwIP options", "lwip_version"):
        "the board package ships STM32duino's lwIP 2.1.3, the bootloader CubeMX's 2.1.2; "
        "2.1.3 is a bug-fix release of the same stack, so the same options mean the same thing",
    # RS232
    ("RS232", "uart"):
        "same wires: PC10/PC11 reach both UART4 (AF8) and USART3 (AF7). The board "
        "package's Serial4 owns UART4 on PH13/PH14, so RS232 takes USART3 there "
        "(cores/arduino/main.cpp, ALT1)",
    ("RS232", "pin_pull"):
        "STM32duino's pin table pulls UART pins up; with the transceiver shut down "
        "(PB10 low) the pull-up holds RX idle instead of floating, and TX is driven",
    # RS485
    ("RS485", "fifo"):
        "the fixture drains the USART FIFO in its own ISR; STM32duino's driver takes "
        "one byte per interrupt with the FIFO off. Bytes on the wire are the same",
    ("RS485", "irq_priority"): _NVIC,
    ("RS485", "pin_pull_tx_rx"):
        "STM32duino's pin table pulls UART pins up; TX is driven and RX is driven by "
        "the transceiver, so the pull only matters while the USART is off",
    # KNX
    ("KNX TP", "rx_edge"):
        "the fixture captures both edges to measure pulse widths for the panel; the "
        "application's data link layer needs only the falling edge (start of a pulse)",
    ("KNX TP", "irq_priority"):
        "the application's TP1 link layer is one state machine driven from both timer "
        "ISRs (stknx_tp1.c), so they share a priority and never preempt each other; "
        "the fixture's engine keeps capture and transmit apart and wants TX first. " + _NVIC,
    # BOR
    ("watchdog, option bytes, BOR", "bor_read"):
        "the bootloader reports the BOR level at every boot (IEC-06); the application "
        "has nothing to add to that line",
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _text(path):
    p = Path(path)
    if not p.exists():
        return None
    return read_text(p).replace("\r\n", "\n")


def _strip_comments(t):
    t = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    return re.sub(r"//[^\n]*", "", t)


def _func(path, name):
    """Body of C function `name` (comments stripped), or None."""
    t = _text(path)
    if t is None:
        return None
    t = _strip_comments(t)
    m = re.search(r"^[^\n;{}#]*?\b%s\s*\([^;{]*?\)\s*\{" % re.escape(name), t, re.M)
    if not m:
        return None
    i = t.index("{", m.start())
    depth = 0
    for j in range(i, len(t)):
        if t[j] == "{":
            depth += 1
        elif t[j] == "}":
            depth -= 1
            if depth == 0:
                return t[i:j + 1]
    return None


def _norm_ws(s):
    return re.sub(r"\s+", " ", s).strip()


def _norm_val(s):
    """A value with the spacing around , ( ) | removed: formatting is not config."""
    return re.sub(r"\s*([,()|])\s*", r"\1", _norm_ws(s))


def _assigns(text, var):
    """`var.a.b = value;` -> {'a.b': value}. Later assignments win."""
    out = {}
    for m in re.finditer(r"\b%s\.([\w.]+)\s*=\s*([^;]+);" % re.escape(var), text):
        out[m.group(1)] = _norm_val(m.group(2))
    return out


def _or_set(v):
    """'A | B' -> 'A|B' sorted, so the order of ORed flags does not matter."""
    return "|".join(sorted(_norm_ws(x) for x in v.split("|")))


def _strip_prefix(v, prefix):
    v = v.strip()
    return v[len(prefix):] if v.startswith(prefix) else v


def _num(v):
    """'2', '0x30', '64U', '(2U)' -> int, else None."""
    v = v.strip().strip("()").rstrip("uUlL")
    try:
        return int(v, 0)
    except ValueError:
        return None


def _define(text, name):
    if text is None:
        return None
    m = re.search(r"^[ \t]*#\s*define\s+%s\b[ \t]+([^\n]*?)\s*(?:/\*.*)?$" % re.escape(name), text, re.M)
    return _norm_ws(m.group(1)) if m else None


def _pin(port_macro, pin_macro):
    """GPIOB + GPIO_PIN_14 -> PB14."""
    p = re.search(r"GPIO([A-K])", port_macro or "")
    n = re.search(r"GPIO_PIN_(\d+)", pin_macro or "")
    if not p or not n:
        return None
    return "P%s%s" % (p.group(1), n.group(1))


def _pins_of_mask(port_letter, mask):
    return ["P%s%s" % (port_letter, n) for n in re.findall(r"GPIO_PIN_(\d+)", mask)]


def _pinmap_pull(pp_text, pin, periph):
    """Pull of `pin` (PC10, or PC10_ALT1) for `periph` in PeripheralPins_*.c."""
    if pp_text is None or pin is None:
        return None
    m = re.match(r"P([A-K])(\d+)(_ALT\d)?$", pin)
    if not m:
        return None
    name = "P%s_%s%s" % (m.group(1), m.group(2), m.group(3) or "")
    m = re.search(r"\{%s,\s*%s,\s*STM_PIN_DATA\(\w+,\s*(\w+)" % (re.escape(name), periph), pp_text)
    return m.group(1) if m else None


def _variant_pin(variant_text, name):
    v = _define(variant_text, name)
    if v is None:
        return None
    m = re.match(r"P([A-K])(\d+)", v)
    return "P%s%s" % (m.group(1), m.group(2)) if m else v


# --------------------------------------------------------------------------
# rows
# --------------------------------------------------------------------------
def _clock_tree(body):
    """Oscillators, PLL1, bus dividers, voltage scale, flash latency, LSE drive,
    CRS, plus the frequencies they give."""
    if body is None:
        return None
    d = {}
    m = re.search(r"__HAL_PWR_VOLTAGESCALING_CONFIG\((\w+)\)", body)
    d["voltage_scale"] = m.group(1) if m else "(not set)"
    m = re.search(r"__HAL_RCC_LSEDRIVE_CONFIG\((\w+)\)", body)
    d["lse_drive"] = m.group(1) if m else "(not set)"
    m = re.search(r"HAL_PWREx_ConfigSupply\((\w+)\)", body)
    d["supply"] = m.group(1) if m else "(not set)"
    osc = _assigns(body, "RCC_OscInitStruct")
    for k, v in osc.items():
        d["osc." + k] = _or_set(v) if k == "OscillatorType" else v
    clk = _assigns(body, "RCC_ClkInitStruct")
    for k, v in clk.items():
        d["bus." + k] = _or_set(v) if k == "ClockType" else v
    m = re.search(r"HAL_RCC_ClockConfig\([^,]+,\s*(\w+)\)", body)
    d["flash_latency"] = m.group(1) if m else "(not set)"
    for k, v in _assigns(body, "RCC_CRSInitStruct").items():
        d["crs." + k] = v
    # Derived frequencies, so the report says what the numbers mean.
    try:
        src = {"RCC_PLLSOURCE_HSE": 25e6, "RCC_PLLSOURCE_HSI": 64e6,
               "RCC_PLLSOURCE_CSI": 4e6}[osc["PLL.PLLSource"]]
        vco = src / int(osc["PLL.PLLM"]) * int(osc["PLL.PLLN"])
        sysclk = vco / int(osc["PLL.PLLP"])
        hclk = sysclk / int(re.search(r"DIV(\d+)", clk["AHBCLKDivider"]).group(1))
        pclk1 = hclk / int(re.search(r"DIV(\d+)", clk["APB1CLKDivider"]).group(1))
        d["=SYSCLK_MHz"] = "%g" % (sysclk / 1e6)
        d["=HCLK_MHz"] = "%g" % (hclk / 1e6)
        d["=PCLK1_MHz"] = "%g" % (pclk1 / 1e6)
        d["=PLL1Q_MHz"] = "%g" % (vco / int(osc["PLL.PLLQ"]) / 1e6)
    except (KeyError, ValueError, AttributeError):
        pass
    return d


def _hz(d, key):
    try:
        return float(d["=" + key + "_MHz"]) * 1e6
    except (TypeError, KeyError, ValueError):
        return None


def row_clock(BOOT, LIVE):
    b = _clock_tree(_func(BOOT / "Core/Src/main.c", "SystemClock_Config"))
    c = _clock_tree(_func(LIVE / "variants/STM32H7xx/H743/generic_clock.c", "SystemClock_Config"))
    return ("bootloader Core/Src/main.c SystemClock_Config()", b,
            "core variants/STM32H7xx/H743/generic_clock.c", c)


_CLKSEL = re.compile(r"\.(\w+?)ClockSelection\s*=\s*(RCC_\w+);")


def _kernel(path, only=None):
    t = _text(path)
    if t is None:
        return None
    t = _strip_comments(t)
    d = {}
    for m in _CLKSEL.finditer(t):
        name = m.group(1)
        if name == "Periph":
            continue
        if only and name not in only:
            continue
        d[name] = re.sub(r"^RCC_\w+?CLKSOURCE_", "", m.group(2))
    return d


def _pll2(path):
    t = _text(path)
    if t is None:
        return None
    d = {}
    for m in re.finditer(r"\.PLL2\.(PLL2\w+)\s*=\s*([^;]+);", _strip_comments(t)):
        d["PLL2." + m.group(1)] = _norm_ws(m.group(2)).replace("0.0", "0")
    return d


def row_kernel(BOOT, LIVE):
    b = {}
    for path, only in ((BOOT / "USB_DEVICE/Target/usbd_conf.c", ("Usb",)),
                       (BOOT / "TestCase/common/port_can.c", ("Fdcan",)),
                       (BOOT / "TestCase/SD/sd_test.c", ("Sdmmc",)),
                       (BOOT / "TestCase/common/port_adc.c", ("Adc",)),
                       (BOOT / "Core/Src/usart.c", ("Usart234578",)),
                       (BOOT / "Core/Src/rng.c", ("Rng",)),
                       (BOOT / "Core/Src/rtc.c", ("RTC",)),
                       (BOOT / "Core/Src/fmc.c", ("Fmc",))):
        k = _kernel(path, only)
        if not k:
            b = None
            break
        b.update(k)
    if b is not None:
        p2 = _pll2(BOOT / "TestCase/SD/sd_test.c")
        b.update(p2 or {})
    c = {}
    for path in (LIVE / "variants/STM32H7xx/H743/generic_clock.c",
                 LIVE / "libraries/OpenPLC_Ports/src/OpenPLC_CAN.cpp",
                 LIVE / "libraries/OpenPLC_Net/src/openplc_rng.c",
                 LIVE / "libraries/SrcWrapper/src/stm32/rtc.c",
                 LIVE / "libraries/OpenPLC_SDRAM/src/OpenPLC_SDRAM.cpp"):
        k = _kernel(path)
        if k is None:
            c = None
            break
        c.update(k)
    if c is not None:
        c.update(_pll2(LIVE / "variants/STM32H7xx/H743/generic_clock.c") or {})
    return ("bootloader usbd_conf.c, usart.c, rng.c, rtc.c, fmc.c; fixture port_can.c, "
            "port_adc.c, sd_test.c", b,
            "core generic_clock.c, OpenPLC_CAN.cpp, openplc_rng.c, SrcWrapper rtc.c, "
            "OpenPLC_SDRAM.cpp", c)


def row_halconf(BOOT, LIVE):
    keys = ("HSE_VALUE", "LSE_VALUE", "HSE_STARTUP_TIMEOUT", "LSE_STARTUP_TIMEOUT",
            "TICK_INT_PRIORITY", "ETH_TX_DESC_CNT", "ETH_RX_DESC_CNT")

    def get(path):
        t = _text(path)
        if t is None:
            return None
        d = {}
        for k in keys:
            v = _define(t, k)
            if v is not None:
                n = _num(v)
                d[k] = str(n) if n is not None else v
        return d
    return ("bootloader Core/Inc/stm32h7xx_hal_conf.h", get(BOOT / "Core/Inc/stm32h7xx_hal_conf.h"),
            "core system/STM32H7xx/stm32h7xx_hal_conf_default.h",
            get(LIVE / "system/STM32H7xx/stm32h7xx_hal_conf_default.h"))


def _boards_flags(LIVE):
    t = _text(LIVE / "boards.txt")
    if t is None:
        return None
    m = re.search(r"^OPEN-PLC\.menu\.pnum\.PLC_H743\.build\.extra_flags=(.*)$", t, re.M)
    return m.group(1) if m else ""


def row_mpu_cache(BOOT, LIVE):
    bmain = _func(BOOT / "Core/Src/main.c", "main")
    bmpu = _func(BOOT / "Core/Src/main.c", "MPU_Config")
    b = None
    if bmain is not None and bmpu is not None:
        b = {
            "mpu_regions": _norm_ws(bmpu),
            "mpu_before_caches": "yes" if bmain.find("MPU_Config()") < bmain.find("SCB_EnableICache") else "no",
            "icache": "on" if "SCB_EnableICache()" in bmain else "off",
            "dcache": "on" if "SCB_EnableDCache()" in bmain else "off",
            "fault_vectors": "on" if "SCB_SHCSR_MEMFAULTENA_Msk" in bmain else "off",
            "dcache_ram_init": "yes" if "SCB_InvalidateDCache()" in bmain else "no",
        }
    cpre = _func(LIVE / "cores/arduino/main.cpp", "premain")
    cmpu = _func(LIVE / "variants/STM32H7xx/H743/mpu_config.c", "MPU_Config")
    flags = _boards_flags(LIVE)
    c = None
    if cpre is not None and cmpu is not None and flags is not None:
        c = {
            "mpu_regions": _norm_ws(cmpu),
            "mpu_before_caches": "yes" if 0 <= cpre.find("MPU_Config()") < cpre.find("SCB_EnableICache") else "no",
            "icache": "off" if "-DI_CACHE_DISABLED" in flags or "SCB_EnableICache()" not in cpre else "on",
            "dcache": "off" if "-DD_CACHE_DISABLED" in flags or "SCB_EnableDCache()" not in cpre else "on",
            "fault_vectors": "on" if "SCB_SHCSR_MEMFAULTENA_Msk" in cpre else "off",
            "dcache_ram_init": "yes" if "SCB_InvalidateDCache()" in cpre else "no",
        }
    return ("bootloader Core/Src/main.c main(), MPU_Config()", b,
            "core cores/arduino/main.cpp premain(), variants/.../mpu_config.c, boards.txt", c)


def _sdram(text, handle, timing, cmd):
    if text is None:
        return None
    t = _strip_comments(text)
    d = {}
    for k, v in _assigns(t, handle + ".Init").items():
        d["init." + k] = v
    for k, v in _assigns(t, timing).items():
        d["timing." + k] = v
    m = re.search(r"HAL_SDRAM_ProgramRefreshRate\([^,]+,\s*(\w+)\)", t)
    d["refresh_count"] = m.group(1) if m else "(not set)"
    seq = re.findall(r"\b%s\.CommandMode\s*=\s*(\w+)" % re.escape(cmd), t)
    d["power_up_sequence"] = ",".join(seq)
    m = re.search(r"\b%s\.ModeRegisterDefinition\s*=\s*([^;]+);" % re.escape(cmd) + r"(?![\s\S]*\b%s\.ModeRegisterDefinition\s*=)" % re.escape(cmd), t)
    d["mode_register"] = _norm_ws(m.group(1)) if m else "(not set)"
    m = re.search(r"\b%s\.AutoRefreshNumber\s*=\s*(\d+);(?![\s\S]*\b%s\.AutoRefreshNumber)" % (re.escape(cmd), re.escape(cmd)), t)
    d["auto_refresh_number"] = m.group(1) if m else "(not set)"
    return d


def row_sdram(BOOT, LIVE):
    b = _sdram(_text(BOOT / "Core/Src/fmc.c"), "hsdram1", "SdramTiming", "command")
    c = _sdram(_text(LIVE / "libraries/OpenPLC_SDRAM/src/OpenPLC_SDRAM.cpp"), "hsdram1", "t", "cmd")
    return ("bootloader Core/Src/fmc.c", b, "core OpenPLC_SDRAM/src/OpenPLC_SDRAM.cpp", c)


# AS4C32M16SB-7BIN (U6), Alliance datasheet Rev 1.4 table 16; refresh 8192 rows
# per 64 ms. tCK is the CL2 minimum.
SDRAM_SPEC_NS = {"tCK": 10.0, "tRC": 63.0, "tRAS": 42.0, "tXSR": 64.5}
SDRAM_REFRESH_NS = 64e6 / 8192


def sdram_spec_problems(clock, sdram):
    """Datasheet violations at the SDCLK this side's clock tree gives."""
    hclk = _hz(clock or {}, "HCLK")
    if hclk is None or sdram is None:
        return None, ["clock tree or SDRAM settings not found"]
    period = re.search(r"PERIOD_(\d+)", sdram.get("init.SDClockPeriod", ""))
    if not period:
        return None, ["SDClockPeriod not found"]
    sdclk = hclk / int(period.group(1))
    tck = 1e9 / sdclk
    bad = []
    if "CAS_LATENCY_2" in sdram.get("init.CASLatency", "") and tck < SDRAM_SPEC_NS["tCK"]:
        bad.append("tCK %.2f ns < %.1f ns (CL2)" % (tck, SDRAM_SPEC_NS["tCK"]))
    for field, name in (("RowCycleDelay", "tRC"), ("SelfRefreshTime", "tRAS"),
                        ("ExitSelfRefreshDelay", "tXSR")):
        n = _num(sdram.get("timing." + field, ""))
        if n is None:
            bad.append("%s not found" % field)
            continue
        if n * tck < SDRAM_SPEC_NS[name]:
            bad.append("%s %d x %.2f = %.1f ns < %.1f ns" % (name, n, tck, n * tck, SDRAM_SPEC_NS[name]))
    cnt = _num(sdram.get("refresh_count", ""))
    if cnt is None:
        bad.append("refresh count not found")
    elif (cnt + 1) * tck > SDRAM_REFRESH_NS:
        bad.append("refresh every %.0f ns > %.0f ns" % ((cnt + 1) * tck, SDRAM_REFRESH_NS))
    return sdclk, bad


def _safe_outputs_boot(path):
    t = _text(path)
    if t is None:
        return None
    pins = re.findall(r"\{\s*GPIO([A-K]),\s*(\d+)U,\s*(\d)U\s*\}", t)
    return sorted("P%s%s=%s" % (p, n, "high" if h == "1" else "low") for p, n, h in pins) or None


def row_safe_outputs(BOOT, LIVE):
    b = _safe_outputs_boot(BOOT / "IAPServer/safe_outputs.c")
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    k = _text(LIVE / "libraries/OpenPLC_KNX/src/knx_config.h")
    c = None
    if v is not None and k is not None:
        pins = ["%s=low" % _variant_pin(v, "DOUT_%d" % i) for i in range(1, 9)]
        pins += ["%s=low" % _variant_pin(v, "AOUT_%d" % i) for i in (1, 2)]
        tx = _pin(_define(k, "KNX_TP_TX_PORT"), _define(k, "KNX_TP_TX_PIN"))
        # stknx_phy_park(): output data first, high.
        park = _func(LIVE / "libraries/OpenPLC_KNX/src/stknx_phy.cpp", "stknx_phy_park") or ""
        pins.append("%s=%s" % (tx, "high" if "GPIO_PIN_SET" in park else "low"))
        c = sorted(pins)
    return ("bootloader IAPServer/safe_outputs.c", None if b is None else {"pins": ";".join(b)},
            "core variant_PLC_H743.h DOUT/AOUT, OpenPLC_KNX park level",
            None if c is None else {"pins": ";".join(c)})


def row_usb(BOOT, LIVE):
    bd = _text(BOOT / "USB_DEVICE/App/usbd_desc.c")
    bc = _text(BOOT / "USB_DEVICE/Target/usbd_conf.c")
    bh = _text(BOOT / "USB_DEVICE/Target/usbd_conf.h")
    b = None
    if bd and bc and bh:
        init = _assigns(_strip_comments(bc), "hpcd_USB_OTG_FS.Init")
        m = re.search(r"HAL_NVIC_SetPriority\(OTG_FS_IRQn,\s*(\d+),\s*(\d+)\)", bc)
        b = {
            "vid": "0x%04X" % _num(_define(bd, "USBD_VID")),
            "pid": "0x%04X" % _num(_define(bd, "USBD_PID_FS")),
            "manufacturer": _define(bd, "USBD_MANUFACTURER_STRING"),
            "product_string": _define(bd, "USBD_PRODUCT_STRING_FS"),
            "serial": _serial_shape(_func(BOOT / "USB_DEVICE/App/usbd_desc.c", "Get_SerialNum")),
            "vbus_sensing": init.get("vbus_sensing_enable"),
            "speed": init.get("speed"),
            "dma": init.get("dma_enable"),
            "sof": init.get("Sof_enable"),
            "lpm": init.get("lpm_enable"),
            "low_power": init.get("low_power_enable"),
            "self_powered": str(_num(_define(bh, "USBD_SELF_POWERED"))),
            "pins": _usb_pins_boot(bc),
            "irq_priority": "%s/%s" % m.groups() if m else None,
            "fifo": ",".join(re.findall(r"HAL_PCDEx_Set[RT]xFiFo\([^;]*\)", bc)),
        }
    cd = _text(LIVE / "cores/arduino/stm32/usb/usbd_desc.c")
    cc = _text(LIVE / "cores/arduino/stm32/usb/usbd_conf.c")
    ch = _text(LIVE / "cores/arduino/stm32/usb/usbd_conf.h")
    flags = _boards_flags(LIVE)
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    c = None
    if cd and cc and ch and flags is not None and v:
        init = _assigns(_strip_comments(cc), "g_hpcd.Init")
        vid = re.search(r"#define USBD_VID 0x([0-9A-F]{4})", cd)
        pid = re.search(r"#elif defined\(USBD_USE_CDC\)\s*#define USBD_PID\s+0x([0-9A-F]{4})", cd)
        vbus = "ENABLE" if "USBD_VBUS_DETECTION_ENABLE" in flags else "DISABLE"
        man = re.search(r"#elif USBD_VID == 0x0483\s*#define USBD_MANUFACTURER_STRING\s+(\"[^\"]*\")", cd)
        c = {
            "vid": "0x" + vid.group(1) if vid else None,
            "pid": "0x" + pid.group(1) if pid else None,
            "manufacturer": man.group(1) if man else None,
            "product_string": _cdc_product(cd),
            "serial": _serial_shape(_func(LIVE / "cores/arduino/stm32/usb/usbd_desc.c", "Get_SerialNum")),
            "vbus_sensing": vbus,
            "speed": "PCD_SPEED_FULL" if "g_hpcd.Init.speed = PCD_SPEED_FULL" in cc else None,
            "dma": init.get("dma_enable"),
            "sof": init.get("Sof_enable"),
            "lpm": init.get("lpm_enable"),
            "low_power": init.get("low_power_enable"),
            "self_powered": str(_num(_define(ch, "USBD_SELF_POWERED"))),
            "pins": ";".join(sorted(x for x in (_variant_pin(v, "USB_DM_Pin"), _variant_pin(v, "USB_DP_Pin")) if x)),
            "irq_priority": "%s/%s" % (_define(ch, "USBD_IRQ_PRIO"), _define(ch, "USBD_IRQ_SUBPRIO")),
            "fifo": "ep_def table",
        }
    return ("bootloader USB_DEVICE/ (usbd_desc.c, usbd_conf.c/.h)", b,
            "core cores/arduino/stm32/usb/, boards.txt, variant", c)


def _cdc_product(cd):
    m = re.search(r"#elif defined\(USBD_USE_CDC\)\s*#define USBD_CLASS_PRODUCT_HS_STRING[^\n]*\n\s*"
                  r"#define USBD_CLASS_PRODUCT_FS_STRING\s+([^\n]+)", cd)
    return _norm_ws(m.group(1)) if m else None


def _serial_shape(body):
    if body is None:
        return None
    word = {m.group(1): int(m.group(2)) - 1
            for m in re.finditer(r"deviceserial(\d)\s*=\s*\*\(uint32_t\s*\*\)\s*DEVICE_ID(\d)", body)}
    s = re.search(r"deviceserial(\d)\s*\+=\s*deviceserial(\d)", body)
    parts = re.findall(r"IntToUnicode\(deviceserial(\d),[^,]*,\s*(\d+)U?\)", body)
    if not s or len(parts) != 2 or set(word) != {"0", "1", "2"}:
        return None
    (lo, n1), (hi, n2) = parts
    return "sum=%d+%d hi=%d digits=%s+%s" % (word[s.group(1)], word[s.group(2)], word[hi], n1, n2)


def _usb_pins_boot(text):
    m = re.search(r"GPIO_InitStruct\.Pin\s*=\s*([^;]+);[^}]*?HAL_GPIO_Init\(GPIO([A-K])", text)
    return ";".join(sorted(_pins_of_mask(m.group(2), m.group(1)))) if m else None


def _eth_pins(text):
    """{'PA1', ...} from HAL_ETH_MspInit's GPIO_InitStruct.Pin / HAL_GPIO_Init pairs."""
    if text is None:
        return None
    body = re.search(r"void HAL_ETH_MspInit\(.*?\n\}", text, re.S)
    if not body:
        return None
    pins = []
    for m in re.finditer(r"GPIO_InitStruct\.Pin\s*=\s*([^;]+);.*?HAL_GPIO_Init\(GPIO([A-K])", body.group(0), re.S):
        pins += _pins_of_mask(m.group(2), m.group(1))
    af = sorted(set(re.findall(r"Alternate\s*=\s*(\w+)", body.group(0))))
    return ";".join(sorted(pins)), ",".join(af)


def _ld_lwip(path):
    t = _text(path)
    if t is None:
        return None
    m = re.search(r"\.lwip_sec \(NOLOAD\) :\s*\{(.*?)\}", t, re.S)
    if not m:
        return None
    return ";".join("%s@%s" % (sec, addr) for addr, sec in
                    re.findall(r"ABSOLUTE\((0x[0-9A-Fa-f]+)\);\s*\*\((\.\w+)\)", m.group(1)))


def _phy(t):
    """lan8742.c without comments, whitespace and (void)x; casts."""
    if t is None:
        return None
    return _norm_ws(re.sub(r"\(void\)\s*\w+\s*;", "", _strip_comments(t)))


def row_eth(BOOT, LIVE):
    be = _text(BOOT / "LWIP/Target/ethernetif.c")
    ce = _text(LIVE / "libraries/OpenPLC_Net/src/ethernetif.c")
    bl = _text(BOOT / "LWIP/App/lwip.c")
    cn = _text(LIVE / "libraries/OpenPLC_Net/src/openplc_net_port.c")
    blw = _text(BOOT / "LWIP/Target/lwipopts.h")
    clw = _text(LIVE / "variants/STM32H7xx/H743/STM32lwipopts.h")
    bphy = _text(BOOT / "Drivers/BSP/Components/lan8742/lan8742.c")
    cphy = _text(LIVE / "libraries/OpenPLC_Net/src/lan8742.c")
    btx = _text(BOOT / "IAPServer/eth_tx_nowait.c")
    ctx = _text(LIVE / "libraries/OpenPLC_Net/src/eth_tx_nowait.c")

    def body(t):
        if t is None:
            return None
        t = _strip_comments(t)
        t = re.sub(r"(?m)^\s*#\s*include\b[^\n]*$", "", t)
        return _norm_ws(t)

    def side(e, net, lw, ld, phy, tx, net_init, net_proc):
        if None in (e, net, lw, phy, tx):
            return None
        es = _strip_comments(e)
        pins = _eth_pins(e)
        rxlen = _assigns(es, "heth.Init").get("RxBuffLen", "")
        if rxlen == "ETH_RX_BUFFER_SIZE":
            rxlen = _define(lw, "ETH_RX_BUFFER_SIZE")
        guard = re.search(r"if \(\(SCB->CCR & SCB_CCR_DC_Msk\) != 0U\)\s*\{\s*SCB_InvalidateDCache_by_Addr", es)
        return {
            "media_interface": _assigns(es, "heth.Init").get("MediaInterface"),
            "rx_buffer_len": rxlen,
            "rx_buffer_cnt": str(_num(_define(es, "ETH_RX_BUFFER_CNT") or "")),
            "rmii_pins": pins[0] if pins else None,
            "rmii_af": pins[1] if pins else None,
            "dma_sections": ld,
            "rx_invalidate": "only with D-cache on" if guard else "always",
            "phy_driver": "same" if _phy(phy) == _phy(bphy) else "differs",
            "tx_nowait_code": body(tx),
            "tx_nowait_installed": "yes" if "EthTxNoWait_Install(" in net_init else "no",
            "tx_nowait_released": "yes" if "EthTxNoWait_Release()" in net_proc else "no",
            "eth_irq": "on" if "HAL_ETH_Start_IT(" in es else "off (polled)",
        }
    b = side(be, bl, blw, _ld_lwip(BOOT / "STM32H743IIKX_FLASH.ld"), bphy, btx,
             _func(BOOT / "LWIP/App/lwip.c", "MX_LWIP_Init") or "",
             _func(BOOT / "LWIP/App/lwip.c", "MX_LWIP_Process") or "")
    c = side(ce, cn, clw, _ld_lwip(LIVE / "variants/STM32H7xx/H743/ldscript.ld"), cphy, ctx,
             _func(LIVE / "libraries/OpenPLC_Net/src/openplc_net_port.c", "openplc_net_init") or "",
             _func(LIVE / "libraries/OpenPLC_Net/src/openplc_net_port.c", "openplc_net_process") or "")
    if b and c:
        # the bootloader's MX_LWIP_Init installs from lwip.c, the core from net_port
        pass
    return ("bootloader LWIP/, IAPServer/eth_tx_nowait.c, STM32H743IIKX_FLASH.ld", b,
            "core OpenPLC_Net/src/, ldscript.ld, STM32lwipopts.h", c)


def _pp_if(expr, d):
    """Truth of a #if expression over the macros in d; unknown names are 0,
    as in the C preprocessor. Anything it cannot evaluate counts as true."""
    e = re.sub(r"\bdefined\s*\(\s*(\w+)\s*\)|\bdefined\s+(\w+)",
               lambda m: "1" if (m.group(1) or m.group(2)) in d else "0", expr)

    def val(name, depth=0):
        v = d.get(name, "0")
        if depth > 8:
            return "0"
        return re.sub(r"\b([A-Za-z_]\w*)\b", lambda m: "(%s)" % val(m.group(1), depth + 1), v)
    e = re.sub(r"\b([A-Za-z_]\w*)\b", lambda m: "(%s)" % val(m.group(1)), e)
    e = re.sub(r"\b(0x[0-9A-Fa-f]+|\d+)[uUlL]*\b", r"\1", e)
    e = e.replace("||", " or ").replace("&&", " and ")
    e = re.sub(r"!(?!=)", " not ", e)
    if not re.fullmatch(r"(?:\s|0x[0-9A-Fa-f]+|\d+|[()+\-*/<>=!|&%]|\bnot\b|\band\b|\bor\b)*", e):
        return True
    try:
        return bool(eval(e))  # digits, operators and not/and/or only
    except Exception:
        return True


def _eval_defines(texts, defaults=None):
    """#define/#undef in order over several texts -> {name: value-string}.
    Values that are expressions of other values are evaluated when they can be."""
    d = {}
    for t in list(texts) + ([defaults] if defaults is not None else []):
        t = re.sub(r"\\\n", " ", _strip_comments(t))
        # #ifdef / #ifndef / #else / #endif are followed; any other #if is taken
        # as true (these headers only use it for __cplusplus-style guards).
        stack = []
        for line in t.split("\n"):
            m = re.match(r"^[ \t]*#\s*(ifdef|ifndef|if|else|elif|endif|define|undef)\b[ \t]*(.*)$", line)
            if not m:
                continue
            kind, rest = m.groups()
            live = all(stack)
            if kind in ("ifdef", "ifndef"):
                name = rest.split()[0]
                truth = (name in d) if kind == "ifdef" else (name not in d)
                if name == "__cplusplus":
                    truth = kind == "ifndef"
                stack.append(truth)
            elif kind == "if":
                stack.append(_pp_if(rest, d))
            elif kind in ("else", "elif"):
                if stack:
                    stack[-1] = not stack[-1]
            elif kind == "endif":
                if stack:
                    stack.pop()
            elif not live:
                continue
            elif kind == "undef":
                d.pop(rest.split()[0], None)
            else:
                mm = re.match(r"(\w+)(\([^)]*\))?\s*(.*)$", rest)
                name, params, val = mm.groups()
                d[name] = "(hook)" if params else (_norm_ws(val) or "1")

    def ev(v, depth=0):
        if depth > 8:
            return v
        expr = re.sub(r"\b([A-Za-z_]\w*)\b",
                      lambda m: "(%s)" % ev(d[m.group(1)], depth + 1) if m.group(1) in d else m.group(0), v)
        expr2 = re.sub(r"\b(0x[0-9A-Fa-f]+|\d+)[uUlL]*\b", r"\1", expr)
        if re.fullmatch(r"[0-9A-Fa-fx()+\-*/|&<> \t]+", expr2):
            expr2 = expr2.replace("||", " or ").replace("&&", " and ").replace("/", "//")
            try:
                return str(int(eval(expr2)))  # digits and operators only
            except Exception:
                return v
        return v
    return {k: ev(v) for k, v in d.items()}


def _lwip_version(path):
    t = _text(path)
    if t is None:
        return None
    return ".".join(_define(t, "LWIP_VERSION_" + k) or "?" for k in ("MAJOR", "MINOR", "REVISION"))


def row_lwip(BOOT, LIVE):
    """Every option either side sets, each resolved through that side's own
    lwIP opt.h, so "left at the default" and "set to the default" agree."""
    bt = _text(BOOT / "LWIP/Target/lwipopts.h")
    bo = _text(BOOT / "Middlewares/Third_Party/LwIP/src/include/lwip/opt.h")
    ct1 = _text(LIVE / "libraries/OpenPLC_Net/src/lwipopts_default.h")
    ct2 = _text(LIVE / "variants/STM32H7xx/H743/STM32lwipopts.h")
    co = _text(LIVE / "libraries/STM32duino_LwIP/src/lwip/opt.h")
    if None in (bt, bo, ct1, ct2, co):
        return ("bootloader LWIP/Target/lwipopts.h", None, "core lwipopts_default.h + STM32lwipopts.h", None)
    b = _eval_defines([bt], bo)
    c = _eval_defines([ct1, ct2], co)
    keys = set(_eval_defines([bt])) | set(_eval_defines([ct1, ct2]))
    keys = {k for k in keys if not k.startswith("_") and not k.endswith("_H")
            and k not in ("LWIP_HDR_OPT_H",)}
    bb = {k: b.get(k, "(unset)") for k in keys}
    cc = {k: c.get(k, "(unset)") for k in keys}
    bb["lwip_version"] = _lwip_version(BOOT / "Middlewares/Third_Party/LwIP/src/include/lwip/init.h")
    cc["lwip_version"] = _lwip_version(LIVE / "libraries/STM32duino_LwIP/src/lwip/init.h")
    return ("bootloader LWIP/Target/lwipopts.h (+ its lwIP opt.h defaults)", bb,
            "core OpenPLC_Net/src/lwipopts_default.h + variants/.../STM32lwipopts.h (+ opt.h)", cc)


def row_can(BOOT, LIVE):
    b = _text(BOOT / "TestCase/common/port_can.c")
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    pp = _text(LIVE / "variants/STM32H7xx/H743/PeripheralPins_PLC_H743.c")
    bd = cd = None
    if b:
        pull = re.search(r"g\.Pull\s*=\s*(\w+);", b)
        bd = {"tx": _pin(_define(b, "CAN_TX_PORT"), _define(b, "CAN_TX_PIN")),
              "rx": _pin(_define(b, "CAN_RX_PORT"), _define(b, "CAN_RX_PIN")),
              "pull": pull.group(1) if pull else None}
    if v and pp:
        tx, rx = _variant_pin(v, "CAN_TX"), _variant_pin(v, "CAN_RX")

        def pull(pin, table):
            m = re.search(r"\{P%s_%s,\s*FDCAN1,\s*STM_PIN_DATA\(\w+,\s*(\w+)" % (pin[1], pin[2:]), table)
            return m.group(1) if m else None
        cd = {"tx": tx, "rx": rx, "pull": pull(tx, pp) if pull(tx, pp) == pull(rx, pp) else "mixed"}
    return ("fixture TestCase/common/port_can.c", bd,
            "core variant_PLC_H743.h, PeripheralPins_PLC_H743.c", cd)


def row_rs232(BOOT, LIVE):
    u = _text(BOOT / "Core/Src/usart.c")
    h = _text(BOOT / "Core/Inc/main.h")
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    mc = _text(LIVE / "cores/arduino/main.cpp")
    b = c = None
    if u and h:
        msp = re.search(r"GPIO_InitStruct\.Pin\s*=\s*([^;]+);.*?Pull\s*=\s*(\w+);.*?HAL_GPIO_Init\(GPIO([A-K])", u, re.S)
        b = {"uart": re.search(r"huart4\.Instance\s*=\s*(\w+)", u).group(1),
             "pins": ";".join(sorted(_pins_of_mask(msp.group(3), msp.group(1)))) if msp else None,
             "pin_pull": msp.group(2) if msp else None,
             "enable_pin": _pin(_define(h, "RS232_Enable_GPIO_Port"), _define(h, "RS232_Enable_Pin")),
             "enable_idle": "low"}
    pp = _text(LIVE / "variants/STM32H7xx/H743/PeripheralPins_PLC_H743.c")
    if v and mc and pp:
        m = re.search(r"RS232Serial RS232\((\w+), (\w+), (\w+)\)", mc)
        alt = "_ALT1" if m and "ALT1" in m.group(1) else ""
        per = "USART%s" % _define(v, "RS232_UART_INSTANCE") if alt else "UART4"
        pulls = {_pinmap_pull(pp, (_variant_pin(v, "RS232_TX") or "") + alt, per),
                 _pinmap_pull(pp, (_variant_pin(v, "RS232_RX") or "") + alt, per)}
        c = {"uart": "USART%s" % _define(v, "RS232_UART_INSTANCE") if "ALT1" in (m.group(1) if m else "") else "UART4",
             "pins": ";".join(sorted(x for x in (_variant_pin(v, "RS232_TX"), _variant_pin(v, "RS232_RX")) if x)),
             "pin_pull": pulls.pop() if len(pulls) == 1 else "mixed",
             "enable_pin": _variant_pin(v, "RS232_EN"),
             "enable_idle": "low" if m and m.group(3) == "RS232_EN" else None}
    return ("bootloader Core/Src/usart.c, main.h", b, "core main.cpp RS232, variant", c)


def row_rs485(BOOT, LIVE):
    p = _text(BOOT / "TestCase/common/port_rs485.c")
    ph = _text(BOOT / "TestCase/common/port_rs485.h")
    pp = _text(LIVE / "variants/STM32H7xx/H743/PeripheralPins_PLC_H743.c")
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    r = _text(LIVE / "cores/arduino/RS485Serial.cpp")
    uc = _text(LIVE / "libraries/SrcWrapper/src/stm32/uart.c")
    uh = _text(LIVE / "cores/arduino/stm32/uart.h")
    b = c = None
    if p and ph:
        port = _define(ph, "PORT_RS485_DIR_PORT")
        pin = {k: _pin(port, _define(ph, "PORT_RS485_%s_PIN" % k)) for k in ("DIR", "TX", "RX")}
        pulls = {k: re.search(r"gpio\.Pull\s*=\s*GPIO_(\w+);(?:(?!gpio\.Pull)[^}])*?gpio\.Pin\s*=\s*PORT_RS485_%s_PIN" % k, p)
                 for k in ("DIR", "TX", "RX")}
        pulls = {k: (m.group(1) if m else None) for k, m in pulls.items()}
        de = re.search(r"HAL_RS485Ex_Init\([^,]+,\s*(\w+),\s*(\w+?)u?,\s*(\w+?)u?\)", p)
        prio = re.search(r"HAL_NVIC_SetPriority\(USART2_IRQn,\s*(\d+),\s*(\d+)\)", p)
        init = _assigns(p, "huart_rs485.Init")
        b = {"usart": "USART2",
             "de": "hardware (USART DE)" if de else "software",
             "de_polarity": _strip_prefix(de.group(1), "UART_DE_POLARITY_") if de else None,
             "de_assert_deassert": "%s/%s" % (de.group(2), de.group(3)) if de else None,
             "de_pull": "GPIO_" + pulls["DIR"] if pulls["DIR"] else None,
             "pins": "DE=%s;RX=%s;TX=%s" % (pin["DIR"], pin["RX"], pin["TX"]),
             "oversampling": init.get("OverSampling"),
             "one_bit": init.get("OneBitSampling"),
             "fifo": "on" if "HAL_UARTEx_EnableFifoMode" in p else "off",
             "pin_pull_tx_rx": "TX %s, RX %s" % (pulls["TX"], pulls["RX"]),
             "irq_priority": "%s/%s" % prio.groups() if prio else None}
    if v and r and uc and uh and pp:
        hw = "USART_CR3_DEM" in r and "PinMap_UART_RTS" in r
        c = {"usart": "USART%s" % _define(v, "RS485_UART_INSTANCE"),
             "de": "hardware (USART DE)" if hw else "software",
             "de_polarity": "HIGH" if "u->CR3 &= ~USART_CR3_DEP" in r else None,
             "de_assert_deassert": "0/0" if "~(USART_CR1_DEAT | USART_CR1_DEDT)" in r else None,
             "de_pull": "GPIO_PULLDOWN" if "g.Pull = GPIO_PULLDOWN" in r else None,
             "pins": "DE=%s;RX=%s;TX=%s" % (_variant_pin(v, "RS485_DIR"), _variant_pin(v, "RS485_RX"),
                                            _variant_pin(v, "RS485_TX")),
             "oversampling": _assigns(uc, "huart->Init").get("OverSampling"),
             "one_bit": _assigns(uc, "huart->Init").get("OneBitSampling"),
             "fifo": "on" if "HAL_UARTEx_EnableFifoMode" in uc else "off",
             "pin_pull_tx_rx": "TX %s, RX %s" % (
                 (_pinmap_pull(pp, _variant_pin(v, "RS485_TX"), "USART2") or "?").replace("GPIO_", ""),
                 (_pinmap_pull(pp, _variant_pin(v, "RS485_RX"), "USART2") or "?").replace("GPIO_", "")),
             "irq_priority": "%s/%s" % (_define(uh, "UART_IRQ_PRIO"), _define(uh, "UART_IRQ_SUBPRIO") or "0")}
    return ("fixture TestCase/common/port_rs485.c", b, "core RS485Serial.cpp, SrcWrapper uart.c, variant", c)


def row_adc_dac_vref(BOOT, LIVE):
    dac_b = _text(BOOT / "TestCase/common/port_dac.c")
    dac_c = _text(LIVE / "libraries/OpenPLC_Ports/src/openplc_ao_dac.c")
    vb = _text(BOOT / "TestCase/common/port_vref.c")
    vc = _text(LIVE / "libraries/OpenPLC_Ports/src/OpenPLC_Ports.cpp")

    def dac(t):
        if t is None:
            return None
        return {("dac." + k): v for k, v in _assigns(_strip_comments(t), "cfg").items()}

    def vref(t):
        if t is None:
            return None
        m = re.search(r"VREFBUF_VoltageScalingConfig\((\w+)\)", t)
        hiz_off = ("HIGH_IMPEDANCE_DISABLE" in t) or ("VREFBUF_CSR_HIZ | VREFBUF_CSR_ENVR, VREFBUF_CSR_ENVR" in t)
        return {"vref.scale": m.group(1) if m else None, "vref.hiz": "off" if hiz_off else "on",
                "vref.clock": "on" if "__HAL_RCC_VREF_CLK_ENABLE" in t else "off"}
    b = c = None
    if dac(dac_b) is not None and vref(vb) is not None:
        b = dict(dac(dac_b), **vref(vb))
    if dac(dac_c) is not None and vref(vc) is not None:
        c = dict(dac(dac_c), **vref(vc))
    return ("fixture TestCase/common/port_dac.c, port_vref.c", b,
            "core openplc_ao_dac.c, OpenPLC_Ports.cpp", c)


def row_rtc(BOOT, LIVE):
    def get(path):
        t = _text(path)
        if t is None:
            return None
        d = {k: v for k, v in _assigns(_strip_comments(t), "hrtc.Init").items()
             if k in ("HourFormat", "AsynchPrediv", "SynchPrediv")}
        m = re.search(r"RTCClockSelection\s*=\s*(\w+)", _strip_comments(t))
        d["clock"] = m.group(1) if m else None
        return d
    return ("bootloader Core/Src/rtc.c", get(BOOT / "Core/Src/rtc.c"),
            "core SrcWrapper/src/stm32/rtc.c", get(LIVE / "libraries/SrcWrapper/src/stm32/rtc.c"))


def row_knx(BOOT, LIVE):
    f = _text(BOOT / "TestCase/KNX/knx_test.c")
    k = _text(LIVE / "libraries/OpenPLC_KNX/src/knx_config.h")
    ph = _text(LIVE / "libraries/OpenPLC_KNX/src/stknx_phy.cpp")
    tp = _text(LIVE / "libraries/OpenPLC_KNX/src/stknx_tp1.h")
    b = c = None
    if f:
        cap = _func(BOOT / "TestCase/KNX/knx_test.c", "knx_capture_start") or ""
        tx = _func(BOOT / "TestCase/KNX/knx_test.c", "knx_tx_start") or f
        p1 = re.search(r"HAL_NVIC_SetPriority\(TIM1_CC_IRQn,\s*(\d+)u?", f)
        p12 = re.search(r"HAL_NVIC_SetPriority\(TIM8_BRK_TIM12_IRQn,\s*(\d+)u?", f)
        edge = re.search(r"ic\.ICPolarity\s*=\s*TIM_ICPOLARITY_(\w+)", f)
        b = {"tx_pin": _pin(_define(f, "KNX_TX_PORT"), _define(f, "KNX_TX_PIN")),
             "tx_timer": "TIM12_CH1 AF2" if "GPIO_AF2_TIM12" in f and "TIM_CHANNEL_1" in f else None,
             "tx_polarity": "active low" if _define(f, "KNX_TX_OCPOLARITY") == "TIM_OCPOLARITY_LOW" else "active high",
             "tx_idle": "high" if _define(f, "KNX_TX_IDLE_PINSTATE") == "GPIO_PIN_SET" else "low",
             "tx_ccr_preload": "on" if "TIM_CCMR1_OC1PE" in f else "off",
             "tx_prescaler": "1" if "s_htim12.Init.Prescaler         = 0u" in f else None,
             "bit_us/pulse_us": "%s/%s" % (_num(_define(f, "KNX_BIT_US")), _num(_define(f, "KNX_PULSE_US"))),
             "rx_pin": _pin(_define(f, "KNX_RX_PORT"), _define(f, "KNX_RX_PIN")),
             "rx_timer": "TIM1_CH3 AF1" if "GPIO_AF1_TIM1" in cap and "TIM_CHANNEL_3" in f else None,
             "rx_pull": "GPIO_PULLUP" if "g.Pull      = GPIO_PULLUP" in cap else None,
             "rx_tick": "1 us" if "(clk / 1000000u) - 1u" in cap else None,
             "rx_edge": edge.group(1) if edge else None,
             "irq_priority": "TIM12=%s TIM1=%s" % (p12.group(1) if p12 else "?", p1.group(1) if p1 else "?")}
    if k and ph and tp:
        start = _func(LIVE / "libraries/OpenPLC_KNX/src/stknx_phy.cpp", "stknx_phy_start") or ""
        park = _func(LIVE / "libraries/OpenPLC_KNX/src/stknx_phy.cpp", "stknx_phy_park") or ""
        rx_init = re.search(r"g\.Pin\s*=\s*KNX_TP_RX_PIN;.*?g\.Pull\s*=\s*(\w+);", start, re.S)
        edge = re.search(r"TIMER_INPUT_CAPTURE_(\w+)", start)
        pr = _define(k, "KNX_TP_IRQ_PRIORITY")
        c = {"tx_pin": _pin(_define(k, "KNX_TP_TX_PORT"), _define(k, "KNX_TP_TX_PIN")),
             "tx_timer": "TIM12_CH1 AF2" if _define(k, "KNX_TP_TX_TIM") == "TIM12" and _define(k, "KNX_TP_TX_AF") == "GPIO_AF2_TIM12" and "TIMER_OUTPUT_COMPARE_PWM1" in start else None,
             "tx_polarity": "active low" if "TIM_CCER_CC1P" in start else "active high",
             "tx_idle": "high" if "GPIO_PIN_SET" in park else "low",
             "tx_ccr_preload": "on",  # HardwareTimer enables OC preload in PWM mode
             "tx_prescaler": "1" if "s_tx->setPrescaleFactor(1)" in start else None,
             "bit_us/pulse_us": "%s/%s" % (_num(_define(tp, "STKNX_BIT_US")), _num(_define(tp, "STKNX_PULSE_US"))),
             "rx_pin": _pin(_define(k, "KNX_TP_RX_PORT"), _define(k, "KNX_TP_RX_PIN")),
             "rx_timer": "TIM1_CH3 AF1" if _define(k, "KNX_TP_RX_TIM") == "TIM1" and _define(k, "KNX_TP_RX_AF") == "GPIO_AF1_TIM1" and "setMode(3," in start else None,
             "rx_pull": rx_init.group(1) if rx_init else None,
             "rx_tick": "1 us" if "getTimerClkFreq() / 1000000u" in start else None,
             "rx_edge": edge.group(1) if edge else None,
             "irq_priority": "TIM12=%s TIM1=%s" % (_num(pr or ""), _num(pr or ""))}
    return ("fixture TestCase/KNX/knx_test.c", b, "core OpenPLC_KNX knx_config.h, stknx_phy.cpp", c)


def row_sd(BOOT, LIVE):
    f = _text(BOOT / "TestCase/SD/sd_test.c")
    fh = _text(BOOT / "TestCase/SD/sd_test.h")
    v = _text(LIVE / "variants/STM32H7xx/H743/variant_PLC_H743.h")
    pp = _text(LIVE / "variants/STM32H7xx/H743/PeripheralPins_PLC_H743.c")
    bsp = _text(LIVE / "libraries/OpenPLC_SD/src/bsp_sd.c")
    b = c = None
    if f:
        init = _assigns(_strip_comments(f), "hsd1.Init")
        det = _define(f, "SD_TEST_DETECT_PORT") or _define(fh or "", "SD_TEST_DETECT_PORT")
        b = {"clock_edge": _strip_prefix(init.get("ClockEdge", ""), "SDMMC_"),
             "power_save": _strip_prefix(init.get("ClockPowerSave", ""), "SDMMC_"),
             "bus_wide": _strip_prefix(init.get("BusWide", ""), "SDMMC_"),
             "hw_flow": _strip_prefix(init.get("HardwareFlowControl", ""), "SDMMC_"),
             "clock_div": init.get("ClockDiv"),
             "pins": ";".join(sorted(sum((_pins_of_mask(port, mask) for mask, port in re.findall(
                 r"gpio\.Pin\s*=\s*([^;]+);[^}]*?HAL_GPIO_Init\(GPIO([A-K])",
                 _func(BOOT / "TestCase/SD/sd_test.c", "SD_Test_GPIO_ClockInit") or "")), []))),
             "pin_pull": "GPIO_NOPULL" if re.search(r"gpio\.Pull\s*=\s*GPIO_NOPULL;\s*gpio\.Speed", f) else None,
             "detect": "%s pull-up" % _pin(det, _define(f, "SD_TEST_DETECT_PIN")) if det else None}
    if v and pp and bsp:
        def pull(pin):
            m = re.search(r"\{%s,\s*SDMMC1,\s*STM_PIN_DATA\(\w+,\s*(\w+)" % pin, pp)
            return m.group(1) if m else None
        sd_pins = sorted("P%s%s" % m for m in re.findall(r"\{P([A-K])_(\d+),\s*SDMMC1,", pp))
        pulls = {pull("%s_%s" % (x[:2], x[2:])) for x in sd_pins}
        c = {"clock_edge": "CLOCK_EDGE_RISING" if "SDMMC_CLOCK_EDGE_RISING" in bsp else None,
             "power_save": "CLOCK_POWER_SAVE_DISABLE" if "SDMMC_CLOCK_POWER_SAVE_DISABLE" in bsp else None,
             "bus_wide": _strip_prefix(_define(v, "SD_BUS_WIDE") or "", "SDMMC_"),
             "hw_flow": "HARDWARE_FLOW_CONTROL_DISABLE" if "#define SD_HW_FLOW_CTRL          SD_HW_FLOW_CTRL_DISABLE" in bsp else None,
             "clock_div": _define(v, "SD_CLK_DIV"),
             "pins": ";".join(sd_pins),
             "pin_pull": pulls.pop() if len(pulls) == 1 else "mixed",
             "detect": "%s pull-up" % _variant_pin(v, "SDMMC_CD") if "LL_GPIO_PULL_UP" in bsp else None}
    return ("fixture TestCase/SD/sd_test.c", b, "core OpenPLC_SD bsp_sd.c, variant, PeripheralPins", c)


_IWDG = re.compile(r"HAL_IWDG_Init\s*\(|IWDG\d?->KR\s*=")
_OB = re.compile(r"HAL_FLASHEx_OBProgram\s*\(|HAL_FLASH_OB_Launch\s*\(")
_BOR = re.compile(r"FLASH_OPTSR_BOR_LEV|OB_BOR_LEVEL|BOR_LEV")


def _scan(paths, rx):
    hits = []
    for root in paths:
        root = Path(root)
        if not root.exists():
            return None
        for p in sorted(root.rglob("*")):
            if p.suffix not in (".c", ".cpp", ".h") or "stm32h7xx_hal" in p.name or "stm32h7xx_ll" in p.name:
                continue
            if rx.search(_strip_comments(read_text(p))):
                hits.append(p.name)
    return hits


def row_wdg_ob(BOOT, LIVE):
    broots = [BOOT / "Core/Src", BOOT / "IAPServer", BOOT / "TestCase/porttool", BOOT / "TestCase/common"]
    # IWatchdog is the upstream opt-in library: a sketch that includes it starts
    # the watchdog itself. Not scanned, on purpose.
    croots = [LIVE / "cores/arduino", LIVE / "variants/STM32H7xx/H743"] + \
        sorted(p for p in (LIVE / "libraries").glob("OpenPLC_*"))
    b = c = None
    bi, bo, bb = _scan(broots, _IWDG), _scan(broots, _OB), _scan(broots, _BOR)
    ci, co, cb = _scan(croots, _IWDG), _scan(croots, _OB), _scan(croots, _BOR)
    if None not in (bi, bo, bb):
        b = {"iwdg_started": "yes (%s)" % ",".join(bi) if bi else "no",
             "option_bytes_written": "yes (%s)" % ",".join(bo) if bo else "no",
             "bor_read": "yes" if bb else "no"}
    if None not in (ci, co, cb):
        c = {"iwdg_started": "yes (%s)" % ",".join(ci) if ci else "no",
             "option_bytes_written": "yes (%s)" % ",".join(co) if co else "no",
             "bor_read": "yes" if cb else "no"}
    return ("bootloader Core/Src, IAPServer, TestCase/porttool, TestCase/common", b,
            "core cores/arduino, variant, libraries/OpenPLC_*", c)


ROWS = [
    ("clock tree", row_clock),
    ("kernel clocks", row_kernel),
    ("HAL configuration", row_halconf),
    ("MPU, caches, fault vectors", row_mpu_cache),
    ("SDRAM controller and timing", row_sdram),
    ("outputs held safe from reset", row_safe_outputs),
    ("USB device", row_usb),
    ("Ethernet", row_eth),
    ("lwIP options", row_lwip),
    ("CAN pins", row_can),
    ("RS232", row_rs232),
    ("RS485", row_rs485),
    ("DAC and VREFBUF", row_adc_dac_vref),
    ("RTC", row_rtc),
    ("KNX TP", row_knx),
    ("SD card", row_sd),
    ("watchdog, option bytes, BOR", row_wdg_ob),
]


def _short(v):
    v = str(v)
    return v if len(v) <= 70 else v[:67] + "..."


def check(BOOT, LIVE):
    """Run every row; returns (failed, skipped). Prints its own sections."""
    BOOT, LIVE = Path(BOOT), Path(LIVE)
    failed = skipped = 0
    allowed_seen = []
    stale = []
    results = {}
    seen_keys = {}
    Section("hardware configuration: bootloader / fixture vs board package")
    for name, fn in ROWS:
        bl, b, cl, c = fn(BOOT, LIVE)
        results[name] = (b, c)
        if b is None or c is None:
            Warn("SKIP  %s" % name)
            for lab, val in ((bl, b), (cl, c)):
                if val is None:
                    Warn("        not found in: %s" % lab)
            skipped += 1
            continue
        bad = []
        seen_keys[name] = set(b) | set(c)
        for key in sorted(set(b) | set(c)):
            bv, cv = b.get(key, "(absent)"), c.get(key, "(absent)")
            reason = ALLOWED.get((name, key))
            if bv == cv:
                if reason:
                    stale.append((name, key))
                continue
            if reason:
                allowed_seen.append((name, key, bv, cv, reason))
            else:
                bad.append((key, bv, cv))
        n_allowed = sum(1 for a in allowed_seen if a[0] == name)
        if bad:
            Fail("DIFF  %s" % name)
            Fail("        %s" % bl)
            Fail("        %s" % cl)
            for key, bv, cv in bad:
                Fail("        %-28s boot %s" % (key, _short(bv)))
                Fail("        %-28s core %s" % ("", _short(cv)))
            failed += 1
        else:
            Ok("OK    %s  (%d key(s)%s)" % (name, len(set(b) | set(c)),
                                            ", %d allowed difference(s)" % n_allowed if n_allowed else ""))

    # The SDRAM against its datasheet, at each side's own SDRAM clock.
    clk = results.get("clock tree", (None, None))
    sd = results.get("SDRAM controller and timing", (None, None))
    for i, side in enumerate(("bootloader", "core")):
        sdclk, bad = sdram_spec_problems(clk[i], sd[i])
        if sdclk is None:
            Warn("SKIP  SDRAM within the AS4C32M16SB datasheet (%s): %s" % (side, "; ".join(bad)))
            skipped += 1
        elif bad:
            Fail("FAIL  SDRAM outside the AS4C32M16SB datasheet (%s, SDCLK %.0f MHz)" % (side, sdclk / 1e6))
            for x in bad:
                Fail("        %s" % x)
            failed += 1
        else:
            Ok("OK    SDRAM within the AS4C32M16SB datasheet (%s, SDCLK %.0f MHz)" % (side, sdclk / 1e6))

    Section("hardware configuration: allowed differences (reason each)")
    for name, key, bv, cv, reason in allowed_seen:
        print("  [%s] %s: boot %s / core %s" % (name, key, _short(bv), _short(cv)))
        print("        why: %s" % reason)
    for name, key in stale:
        Fail("STALE [%s] %s is listed as an allowed difference but both sides agree: "
             "delete it from ALLOWED in tools/hwconfig_mirror.py" % (name, key))
        failed += 1
    for name, key in sorted(ALLOWED):
        if name not in results:
            Fail("STALE allowed difference for unknown row [%s] %s" % (name, key))
            failed += 1
        elif name in seen_keys and key not in seen_keys[name]:
            Fail("STALE [%s] %s is listed as an allowed difference but neither side has "
                 "that key any more: delete it from ALLOWED" % (name, key))
            failed += 1
    return failed, skipped
