"""Host tests for src/cli/cli.py. Run from the repo root: python3 -m unittest tests.test_cli -v"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "cli"))
import cli


class FakePort:
    is_open = True

    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(bytes(data))

    def flush(self):
        pass

    def close(self):
        self.is_open = False


def run(func, *args, **kwargs):
    """Call func, return (result, printed output)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = func(*args, **kwargs)
    return result, out.getvalue()


def reply(type_byte, body):
    return cli.build_frame(type_byte, body)


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        cli.serial_port = None
        cli.incoming = None
        cli.error_seen = False
        cli.last_message = None
        cli.retry_message = None
        cli.rekey_status = None
        cli.status_quiet = False
        cli.rekey_idle.set()
        cli.last_rekey_time = -cli.REKEY_DEBOUNCE
        cli.last_retry_time = -cli.RETRY_GUARD
        cli.last_psk_path = None
        self.addCleanup(setattr, cli, "serial_port", None)

    def connect_fake(self):
        cli.serial_port = FakePort()
        return cli.serial_port


class CrcAndFrameTests(CliTestCase):
    def test_crc_check_value(self):
        self.assertEqual(cli.crc16_ccitt_false(b"123456789"), 0x29B1)

    def test_build_frame_layout(self):
        frame = cli.build_frame(0x83, b"abc")
        self.assertEqual(frame[0], cli.SYNC_BYTE)
        self.assertEqual(frame[1], 0x83)
        self.assertEqual(frame[2:5], b"abc")
        crc = cli.crc16_ccitt_false(b"\x83abc")
        self.assertEqual(frame[5:], crc.to_bytes(2, "little"))

    def test_reply_body_length(self):
        self.assertEqual(cli.reply_body_length(0x80 | 5), 5)
        self.assertEqual(cli.reply_body_length(0x80 | 32), 32)
        self.assertIsNone(cli.reply_body_length(0x80))
        self.assertIsNone(cli.reply_body_length(0x80 | 33))
        for t in (cli.CMD_KEYEX, cli.CMD_REKEY, cli.CMD_STATUS, cli.CMD_RESET,
                  cli.REPLY_ERROR, cli.REPLY_EVENT):
            self.assertEqual(cli.reply_body_length(t), 1)
        self.assertIsNone(cli.reply_body_length(0x10))


class FrameParserTests(CliTestCase):
    def test_valid_frame(self):
        p = cli.FrameParser()
        self.assertEqual(p.feed(reply(0x82, b"hi"), now=1.0), [(0x82, b"hi")])

    def test_two_frames_with_garbage_between(self):
        p = cli.FrameParser()
        data = reply(cli.CMD_STATUS, b"\x03") + b"\x00\xff" + reply(0x81, b"x")
        self.assertEqual(p.feed(data, now=1.0), [(cli.CMD_STATUS, b"\x03"), (0x81, b"x")])

    def test_split_across_feeds(self):
        p = cli.FrameParser()
        frame = reply(0x83, b"abc")
        self.assertEqual(p.feed(frame[:3], now=1.0), [])
        self.assertEqual(p.feed(frame[3:], now=1.01), [(0x83, b"abc")])

    def test_bad_crc_dropped_and_recovers(self):
        p = cli.FrameParser()
        bad = bytearray(reply(0x82, b"hi"))
        bad[-1] ^= 0x01
        self.assertEqual(p.feed(bytes(bad), now=1.0), [])
        self.assertEqual(p.feed(reply(0x82, b"ok"), now=1.01), [(0x82, b"ok")])

    def test_single_bit_flips_rejected(self):
        frame = reply(0x84, b"data")
        for i in range(1, len(frame)):
            for bit in range(8):
                mutated = bytearray(frame)
                mutated[i] ^= 1 << bit
                p = cli.FrameParser()
                got = p.feed(bytes(mutated), now=1.0)
                self.assertNotIn((0x84, b"data"), got, "byte %d bit %d" % (i, bit))

    def test_timeout_resets_partial_frame(self):
        p = cli.FrameParser()
        frame = reply(0x83, b"abc")
        p.feed(frame[:4], now=1.0)
        # Rest arrives long after the timeout: half-frame is discarded.
        self.assertEqual(p.feed(frame[4:], now=1.0 + cli.PARSER_TIMEOUT + 1), [])
        self.assertEqual(p.feed(reply(0x81, b"z"), now=5.0), [(0x81, b"z")])

    def test_unknown_type_resyncs_on_sync_byte(self):
        p = cli.FrameParser()
        data = bytes([cli.SYNC_BYTE, cli.SYNC_BYTE]) + reply(0x81, b"q")[1:]
        self.assertEqual(p.feed(data, now=1.0), [(0x81, b"q")])


class ChunkTextTests(CliTestCase):
    def test_short(self):
        self.assertEqual(cli.chunk_text("hello"), [b"hello"])

    def test_empty(self):
        self.assertEqual(cli.chunk_text(""), [])

    def test_exact_limit_is_one_chunk(self):
        self.assertEqual(len(cli.chunk_text("a" * 32)), 1)

    def test_splits_and_reassembles(self):
        text = "a" * 70
        chunks = cli.chunk_text(text)
        self.assertEqual([len(c) for c in chunks], [32, 32, 6])
        self.assertEqual(b"".join(chunks), text.encode())

    def test_never_splits_multibyte_character(self):
        text = "é" * 40  # 2 bytes each
        chunks = cli.chunk_text(text)
        for c in chunks:
            self.assertLessEqual(len(c), 32)
            c.decode("utf-8")
        self.assertEqual(b"".join(chunks).decode(), text)


class PskTests(CliTestCase):
    def test_valid(self):
        with open("k.bin", "wb") as f:
            f.write(bytes(range(16)))
        self.assertEqual(cli.read_psk("k.bin"), bytes(range(16)))

    def test_wrong_size(self):
        with open("k.bin", "wb") as f:
            f.write(b"short")
        with self.assertRaisesRegex(ValueError, "exactly 16 bytes, it has 5"):
            cli.read_psk("k.bin")

    def test_missing(self):
        with self.assertRaisesRegex(ValueError, "cannot read PSK"):
            cli.read_psk("nope.bin")


class NameHelperTests(CliTestCase):
    def test_state_name(self):
        self.assertEqual(cli.state_name(3), "SECURE")
        self.assertEqual(cli.state_name(9), "unknown (9)")

    def test_safe_file_name(self):
        self.assertEqual(cli.safe_file_name(b"../../etc/passwd"), "passwd")
        self.assertEqual(cli.safe_file_name(b"..\\..\\evil.txt"), "evil.txt")
        self.assertEqual(cli.safe_file_name(b"a<b>:c.txt"), "abc.txt")
        self.assertEqual(cli.safe_file_name(b""), "file")
        self.assertEqual(cli.safe_file_name(b".."), "file")
        self.assertEqual(cli.safe_file_name(b"a\x00b\n.txt"), "ab.txt")

    def test_free_path_avoids_overwrite(self):
        self.assertEqual(cli.free_path("a.txt"), "received_a.txt")
        open("received_a.txt", "w").close()
        self.assertEqual(cli.free_path("a.txt"), "received_a_1.txt")
        open("received_a_1.txt", "w").close()
        self.assertEqual(cli.free_path("a.txt"), "received_a_2.txt")


def start_frame(data, name=b"f.bin", size=None, crc=None):
    size = len(data) if size is None else size
    crc = zlib.crc32(data) & 0xFFFFFFFF if crc is None else crc
    return (bytes([cli.FILE_MARK, cli.FILE_START]) + size.to_bytes(4, "big")
            + crc.to_bytes(4, "big") + name)


def data_frame(seq, chunk):
    return bytes([cli.FILE_MARK, cli.FILE_DATA]) + seq.to_bytes(2, "big") + chunk


class FileReceiveTests(CliTestCase):
    def test_full_transfer_saved(self):
        data = bytes(range(100))
        run(cli.handle_file_frame, start_frame(data))
        for i in range(0, len(data), 28):
            run(cli.handle_file_frame, data_frame(i // 28, data[i:i + 28]))
        self.assertIsNone(cli.incoming)
        with open("received_f.bin", "rb") as f:
            self.assertEqual(f.read(), data)

    def test_crc_mismatch_not_saved(self):
        data = b"hello world"
        _, out = run(cli.handle_file_frame, start_frame(data, crc=1))
        _, out = run(cli.handle_file_frame, data_frame(0, data))
        self.assertIn("CRC mismatch", out)
        self.assertFalse(os.path.exists("received_f.bin"))

    def test_bad_sizes_refused(self):
        for size in (0, cli.MAX_FILE_SIZE + 1):
            _, out = run(cli.handle_file_frame, start_frame(b"x", size=size))
            self.assertIn("refused", out)
            self.assertIsNone(cli.incoming)

    def test_out_of_order_part_aborts(self):
        data = bytes(60)
        run(cli.handle_file_frame, start_frame(data))
        _, out = run(cli.handle_file_frame, data_frame(1, data[:28]))
        self.assertIn("failed", out)
        self.assertIsNone(cli.incoming)

    def test_overflowing_part_aborts(self):
        run(cli.handle_file_frame, start_frame(b"abc"))
        _, out = run(cli.handle_file_frame, data_frame(0, b"abcdef"))
        self.assertIn("failed", out)
        self.assertIsNone(cli.incoming)

    def test_part_without_start_ignored(self):
        _, out = run(cli.handle_file_frame, data_frame(0, b"abc"))
        self.assertIn("without a start", out)

    def test_new_start_abandons_previous(self):
        run(cli.handle_file_frame, start_frame(b"abcdef", name=b"a"))
        _, out = run(cli.handle_file_frame, start_frame(b"xyz", name=b"b"))
        self.assertIn("abandoned", out)
        self.assertEqual(cli.incoming["name"], "b")

    def test_malformed_frames_ignored(self):
        _, out = run(cli.handle_file_frame, bytes([cli.FILE_MARK, cli.FILE_START, 0, 0]))
        self.assertIn("bad file frame", out)
        _, out = run(cli.handle_file_frame, bytes([cli.FILE_MARK]))
        self.assertIn("bad file frame", out)
        _, out = run(cli.handle_file_frame, bytes([cli.FILE_MARK, ord("Z"), 1, 2, 3]))
        self.assertIn("bad file frame", out)

    def test_hostile_name_stays_in_cwd(self):
        data = b"x"
        run(cli.handle_file_frame, start_frame(data, name=b"../../escape.txt"))
        run(cli.handle_file_frame, data_frame(0, data))
        self.assertTrue(os.path.exists("received_escape.txt"))


class ShowFrameTests(CliTestCase):
    def test_text_message(self):
        _, out = run(cli.show_frame, 0x82, b"hi")
        self.assertEqual(out, "< hi\n")

    def test_invalid_utf8_does_not_crash(self):
        _, out = run(cli.show_frame, 0x82, b"\xff\xfe")
        self.assertTrue(out.startswith("< "))

    def test_file_frame_dispatched(self):
        data = b"abc"
        run(cli.show_frame, 0x80 | len(start_frame(data)), start_frame(data))
        self.assertIsNotNone(cli.incoming)

    def test_error_sets_flag_and_message(self):
        _, out = run(cli.show_frame, cli.REPLY_ERROR, bytes([1]))
        self.assertTrue(cli.error_seen)
        self.assertIn("no session", out)

    def test_unknown_error_code(self):
        _, out = run(cli.show_frame, cli.REPLY_ERROR, bytes([99]))
        self.assertIn("code 99", out)

    def test_status_updates_and_prints(self):
        _, out = run(cli.show_frame, cli.CMD_STATUS, bytes([cli.STATE_SECURE]))
        self.assertEqual(cli.rekey_status, cli.STATE_SECURE)
        self.assertIn("SECURE", out)

    def test_status_quiet_suppresses_print(self):
        cli.status_quiet = True
        _, out = run(cli.show_frame, cli.CMD_STATUS, bytes([cli.STATE_SECURE]))
        self.assertEqual(out, "")
        self.assertEqual(cli.rekey_status, cli.STATE_SECURE)

    def test_keyex_and_reset_replies(self):
        _, out = run(cli.show_frame, cli.CMD_KEYEX, b"\x00")
        self.assertIn("key exchange started", out)
        _, out = run(cli.show_frame, cli.CMD_RESET, bytes([1]))
        self.assertIn("NO_SESSION", out)

    def test_rekey_soon_event_starts_rekey(self):
        with mock.patch.object(cli, "start_auto_rekey") as m:
            run(cli.show_frame, cli.REPLY_EVENT, bytes([cli.EVENT_REKEY_SOON]))
        m.assert_called_once_with("key is near its message limit")

    def test_peer_rekey_event_is_debounced(self):
        with mock.patch.object(cli, "start_auto_rekey") as m:
            run(cli.show_frame, cli.REPLY_EVENT, bytes([cli.EVENT_PEER_REKEY]))
        m.assert_called_once_with("peer started a re-key", force=False)

    def test_event_ignored_while_rekey_running(self):
        cli.rekey_idle.clear()
        with mock.patch.object(cli, "start_auto_rekey") as m:
            run(cli.show_frame, cli.REPLY_EVENT, bytes([cli.EVENT_REKEY_SOON]))
        m.assert_not_called()

    def test_error_6_triggers_rekey_handler(self):
        with mock.patch.object(cli, "handle_rekey_error") as m:
            run(cli.show_frame, cli.REPLY_ERROR, bytes([6]))
        m.assert_called_once()


class SendTests(CliTestCase):
    def test_not_connected(self):
        ok, out = run(cli.send_frame, b"x")
        self.assertFalse(ok)
        self.assertIn("Not connected", out)

    def test_send_frame_writes(self):
        port = self.connect_fake()
        self.assertTrue(cli.send_frame(b"abc"))
        self.assertEqual(port.written, [b"abc"])

    def test_send_frame_serial_error(self):
        port = self.connect_fake()
        port.write = mock.Mock(side_effect=OSError)
        ok, out = run(cli.send_frame, b"abc")
        self.assertFalse(ok)
        self.assertIn("lost", out)

    def test_send_message_frames_and_remembers(self):
        port = self.connect_fake()
        self.assertTrue(cli.send_message(b"hey"))
        self.assertEqual(port.written, [cli.build_frame(0x83, b"hey")])
        self.assertEqual(cli.last_message, b"hey")

    def test_send_message_too_long(self):
        port = self.connect_fake()
        ok, out = run(cli.send_message, b"a" * 33)
        self.assertFalse(ok)
        self.assertEqual(port.written, [])
        self.assertIn("too long", out)

    def test_send_text_chunks(self):
        port = self.connect_fake()
        with mock.patch.object(cli.time, "sleep"):
            _, out = run(cli.send_text, "a" * 70)
        self.assertEqual(len(port.written), 3)
        self.assertIn("3 parts", out)

    def test_send_text_stops_on_failure(self):
        with mock.patch.object(cli.time, "sleep"):
            run(cli.send_text, "a" * 70)  # not connected: must not loop forever

    def test_key_command_sends_psk(self):
        port = self.connect_fake()
        with open("aes_key.bin", "wb") as f:
            f.write(bytes(16))
        run(cli.send_key_command, cli.CMD_KEYEX)
        self.assertEqual(port.written, [cli.build_frame(cli.CMD_KEYEX, bytes(16))])

    def test_key_command_bad_psk(self):
        port = self.connect_fake()
        _, out = run(cli.send_key_command, cli.CMD_REKEY, "missing.bin")
        self.assertEqual(port.written, [])
        self.assertIn("cannot read PSK", out)

    def test_key_command_not_connected(self):
        _, out = run(cli.send_key_command, cli.CMD_KEYEX)
        self.assertIn("Not connected", out)


class SendFileTests(CliTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(cli.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_not_connected(self):
        _, out = run(cli.send_file, "x")
        self.assertIn("Not connected", out)

    def test_missing_and_empty(self):
        self.connect_fake()
        _, out = run(cli.send_file, "nope.bin")
        self.assertIn("cannot read", out)
        open("empty.bin", "wb").close()
        _, out = run(cli.send_file, "empty.bin")
        self.assertIn("empty", out)

    def test_name_too_long(self):
        port = self.connect_fake()
        name = "a" * 23
        with open(name, "wb") as f:
            f.write(b"x")
        _, out = run(cli.send_file, name)
        self.assertIn("too long", out)
        self.assertEqual(port.written, [])

    def test_too_large(self):
        port = self.connect_fake()
        with open("big.bin", "wb") as f:
            f.write(bytes(cli.MAX_FILE_SIZE + 1))
        _, out = run(cli.send_file, "big.bin")
        self.assertEqual(port.written, [])

    def test_sent_frames_round_trip_through_receiver(self):
        port = self.connect_fake()
        data = os.urandom(150)
        with open("blob.bin", "wb") as f:
            f.write(data)
        _, out = run(cli.send_file, "blob.bin")
        self.assertIn("file sent", out)
        self.assertEqual(len(port.written), 1 + 6)  # start + ceil(150/28) parts

        parser = cli.FrameParser()
        for frame in port.written:
            for type_byte, body in parser.feed(frame, now=1.0):
                run(cli.handle_file_frame, body)
        with open("received_blob.bin", "rb") as f:
            self.assertEqual(f.read(), data)

    def test_stops_when_board_reports_error(self):
        port = self.connect_fake()
        with open("blob.bin", "wb") as f:
            f.write(bytes(100))

        def fail_after_first_write(data):
            port.written.append(bytes(data))
            cli.error_seen = True

        port.write = fail_after_first_write
        _, out = run(cli.send_file, "blob.bin")
        self.assertIn("stopped", out)
        self.assertEqual(len(port.written), 1)


class RekeyTests(CliTestCase):
    def test_retry_guard_blocks_repeat(self):
        cli.last_retry_time = cli.time.monotonic()
        with mock.patch.object(cli, "start_auto_rekey") as m:
            _, out = run(cli.handle_rekey_error)
        m.assert_not_called()
        self.assertIn("not sent", out)

    def test_retry_remembers_message_and_starts_rekey(self):
        cli.last_message = b"pending"
        with mock.patch.object(cli, "start_auto_rekey", return_value=True) as m:
            run(cli.handle_rekey_error)
        m.assert_called_once()
        self.assertEqual(cli.retry_message, b"pending")

    def test_failed_rekey_start_clears_retry(self):
        cli.last_message = b"pending"
        with mock.patch.object(cli, "start_auto_rekey", return_value=False):
            run(cli.handle_rekey_error)
        self.assertIsNone(cli.retry_message)

    def test_auto_rekey_debounce(self):
        cli.last_rekey_time = cli.time.monotonic()
        self.assertFalse(cli.start_auto_rekey("x", force=False))

    def test_auto_rekey_without_psk(self):
        self.connect_fake()
        ok, out = run(cli.start_auto_rekey, "x")
        self.assertFalse(ok)
        self.assertIn("not possible", out)

    def test_auto_rekey_sends_frame_and_starts_worker(self):
        port = self.connect_fake()
        with open("aes_key.bin", "wb") as f:
            f.write(bytes(16))
        with mock.patch.object(cli.threading, "Thread") as thread:
            ok, _ = run(cli.start_auto_rekey, "x")
        self.assertTrue(ok)
        self.assertEqual(port.written, [cli.build_frame(cli.CMD_REKEY, bytes(16))])
        thread.return_value.start.assert_called_once()
        self.assertFalse(cli.rekey_idle.is_set())


class PortListTests(CliTestCase):
    def test_no_devices(self):
        with mock.patch.object(cli.list_ports, "comports", return_value=[]):
            _, out = run(cli.print_available_ports)
        self.assertIn("No serial devices", out)

    def test_lists_only_usb_serial(self):
        good = mock.Mock(device="/dev/ttyACM0", description="LoRa", vid=1, pid=2)
        other = mock.Mock(device="/dev/ttyS0", description="uart", vid=3, pid=4)
        novid = mock.Mock(device="/dev/ttyUSB1", description="x", vid=None, pid=None)
        with mock.patch.object(cli.list_ports, "comports", return_value=[good, other, novid]):
            _, out = run(cli.print_available_ports)
        self.assertIn("/dev/ttyACM0", out)
        self.assertNotIn("ttyS0", out)
        self.assertNotIn("ttyUSB1", out)


class ConnectionTests(CliTestCase):
    def test_disconnect_when_not_connected(self):
        _, out = run(cli.disconnect)
        self.assertIn("Not connected", out)

    def test_connect_error(self):
        with mock.patch.object(cli.serial, "serial_for_url", side_effect=OSError):
            _, out = run(cli.connect, "/dev/none")
        self.assertIn("Connection error", out)
        self.assertIsNone(cli.serial_port)

    def test_connect_and_disconnect_loopback(self):
        with mock.patch.object(cli.serial, "serial_for_url") as m:
            m.return_value = mock.Mock(is_open=True, in_waiting=0)
            _, out = run(cli.connect, "loop://")
            self.assertIn("Connected", out)
            _, out = run(cli.connect, "loop://")
            self.assertIn("Already connected", out)
            _, out = run(cli.disconnect)
            self.assertIn("Disconnected", out)
        self.assertIsNone(cli.serial_port)


class MainLoopTests(CliTestCase):
    def run_main(self, lines):
        prompt = mock.Mock(side_effect=lines)
        with mock.patch.object(cli.session, "prompt", prompt):
            _, out = run(cli.main)
        return out

    def test_help_unknown_and_exit(self):
        out = self.run_main(["/help", "/bogus", "", "/exit"])
        self.assertIn("Available commands", out)
        self.assertIn("Unknown command", out)
        self.assertIn("Exiting", out)

    def test_eof_exits(self):
        out = self.run_main([EOFError()])
        self.assertIn("Exiting", out)

    def test_connect_usage(self):
        out = self.run_main(["/connect", "/exit"])
        self.assertIn("Invalid /connect usage", out)

    def test_sendfile_usage(self):
        out = self.run_main(["/sendfile", "/exit"])
        self.assertIn("Usage: /sendfile", out)

    def test_commands_send_frames(self):
        port = self.connect_fake()
        with open("k.bin", "wb") as f:
            f.write(bytes(16))
        self.run_main(["/status", "/reset", "/keyex k.bin", "/rekey k.bin", "/exit"])
        self.assertEqual(port.written, [
            cli.build_frame(cli.CMD_STATUS),
            cli.build_frame(cli.CMD_RESET),
            cli.build_frame(cli.CMD_KEYEX, bytes(16)),
            cli.build_frame(cli.CMD_REKEY, bytes(16)),
        ])
        cli.serial_port = None

    def test_plain_text_sent_as_message(self):
        port = self.connect_fake()
        self.run_main(["hello", "/exit"])
        self.assertEqual(port.written, [cli.build_frame(0x85, b"hello")])
        cli.serial_port = None


if __name__ == "__main__":
    unittest.main()
