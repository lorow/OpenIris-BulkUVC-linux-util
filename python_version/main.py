import dataclasses
import queue
import threading

import numpy as np
import cv2
import usb.core
import usb.util
import fcntl
import v4l2

INTERFACES_TO_GRAB = ["Video"]

INTERFACE_TO_READ_FROM = 3  # todo make detection of it by endpoints

CONTROL_INTERFACE = 0xA1

# as defined in the 1.1 UVC spec
SET_CUR = 0x01
GET_CUR = 0x81

PROBE_CONTROL = 0x01 << 8
PROBE_COMMIT_CONTROL = 0x02 << 8
VS_INTERFACE = 3
VS_PACKET_SIZE = 34

def open_loopback(device="/dev/video10", width=240, height=240):
    fd = open(device, "wb", buffering=0)
    cap = v4l2.v4l2_capability()
    fcntl.ioctl(fd, v4l2.VIDIOC_QUERYCAP, cap)
    fmt = v4l2.v4l2_format()
    fmt.type = v4l2.V4L2_BUF_TYPE_VIDEO_OUTPUT
    fmt.fmt.pix.width = width
    fmt.fmt.pix.height = height
    fmt.fmt.pix.pixelformat = v4l2.V4L2_PIX_FMT_MJPEG
    fmt.fmt.pix.field = v4l2.V4L2_FIELD_NONE
    fmt.fmt.pix.colorspace = v4l2.V4L2_COLORSPACE_JPEG
    fcntl.ioctl(fd, v4l2.VIDIOC_S_FMT, fmt)
    return fd


def push_frame(fd, jpg_bytes):
    fd.write(jpg_bytes)


def get_device_state(dev):
    is_cdc_kernel_driver_active = dev.is_kernel_driver_active(0)
    is_cdc_data_kernel_driver_active = dev.is_kernel_driver_active(1)
    is_video_control_kernel_driver_active = dev.is_kernel_driver_active(2)
    is_video_kernel_driver_active = dev.is_kernel_driver_active(3)

    return (
        is_cdc_kernel_driver_active,
        is_cdc_data_kernel_driver_active,
        is_video_control_kernel_driver_active,
        is_video_kernel_driver_active,
    )


@dataclasses.dataclass(frozen=True)
class OpenIrisDeviceDTO:
    serial_number: str
    device_handle: usb.core.Device


@dataclasses.dataclass(frozen=True)
class FrameData:
    data: bytes
    serial_number: str


class DeviceManager:
    def __init__(
        self,
        serial_number: str,
        device: usb.core.Device,
        out_queue: queue.Queue,
        cancellation_event: threading.Event,
    ):
        self.serial_number = serial_number
        self.device = device
        self.out_queue = out_queue
        self.image_queue = queue.Queue()
        self.cancellation_event = cancellation_event
        self.uvc_reader_thread = None
        self.frame_processing_thread = None
        self.grabbed_interfaces = []

    def _display_device_configuration(self):
        resp = self.device.get_active_configuration()
        print("Device Configuration:")
        print("=" * 10)
        print(resp)
        print("=" * 10)

    def _display_device_state(self):
        device_state = get_device_state(self.device)
        print(f"CDC: {device_state[0]}")
        print(f"CDC Data: {device_state[1]}")
        print(f"Video 1: {device_state[2]}")
        print(f"Video 2: {device_state[3]}")

    def _setup_device_interfaces(self):
        for dev_config in self.device:
            for interface in dev_config:
                interface_name = str(interface)
                if any(
                    [
                        desired_interface in interface_name
                        for desired_interface in INTERFACES_TO_GRAB
                    ]
                ) and self.device.is_kernel_driver_active(interface.bInterfaceNumber):
                    print(
                        f"Grabbing {interface.bInterfaceNumber} for {self.serial_number}"
                    )
                    self.device.detach_kernel_driver(interface.bInterfaceNumber)
                    usb.util.claim_interface(self.device, interface.bInterfaceNumber)
                    self.grabbed_interfaces.append(interface.bInterfaceNumber)

    def _perform_uvc_handshake(self):
        # get ctrl transfer 0xA1, get_cur, probe control, vs interface, packet size
        # bmRequestType: 0xA1 (Device-to-Host, Class, Interface)
        print("First handshake")
        response = self.device.ctrl_transfer(
            CONTROL_INTERFACE, GET_CUR, PROBE_CONTROL, VS_INTERFACE, VS_PACKET_SIZE
        )
        print("First handshake done, we got: ", response.tobytes().hex())

        # 2. SET_CUR Probe: Send it back to 'negotiate'
        # bmRequestType: 0x21 (Host-to-Device, Class, Interface)
        second_response = self.device.ctrl_transfer(
            0x21, SET_CUR, PROBE_CONTROL, VS_INTERFACE, response
        )
        print("Second handshake done, we got: ", second_response)

        # 3. SET_CUR Commit: Tell the device to start its things
        self.device.ctrl_transfer(
            0x21, SET_CUR, PROBE_COMMIT_CONTROL, VS_INTERFACE, response
        )
        print("Stream Committed.")

    def setup_board(self):
        print("Setting up the board, initial board state:")
        self._display_device_configuration()
        self._display_device_state()
        self._setup_device_interfaces()
        print("Interfaces claimed, current device state")
        self._display_device_state()
        self._perform_uvc_handshake()

    def _read_uvc_data(self):
        while True:
            if self.cancellation_event.is_set():
                break

            video_endpoint = self.device[0][(INTERFACE_TO_READ_FROM, 0)][0]
            try:
                data = self.device.read(video_endpoint.bEndpointAddress, 64)  # 4096
                self.image_queue.put(item=data)
            except Exception as e:
                print(
                    f"Encountered problem while reading data from device: {self.serial_number}"
                )
                print(e)
                continue

    def _process_uvc_data(self):
        # 2,0 - start B
        # 2,1 - Start A
        # 2,2 - End B
        # 2,3 - End A

        frames = {"B": b"", "A": b""}

        while True:
            if self.cancellation_event.is_set():
                break

            uvc_data = bytes(self.image_queue.get())
            if not uvc_data:
                continue

            header_index = int(f"{uvc_data[0]}{uvc_data[1]}")
            if header_index == 21 or header_index == 23:
                frame_index = "A"
            if header_index == 20 or header_index == 22:
                frame_index = "B"

            header_length = uvc_data[0]  # HLE field as UVC header is variable
            bytes_to_check = uvc_data[header_length:]
            frames[frame_index] += bytes_to_check
            SOI = frames[frame_index].find(b"\xff\xd8")
            EOI = frames[frame_index].find(b"\xff\xd9")

            if SOI != -1 and EOI != -1:
                if SOI > EOI:
                    # somehow we got a stale SOI, discard it
                    frames[frame_index] = frames[frame_index][EOI + 2 :]
                else:
                    jpg_data = frames[frame_index][SOI : EOI + 2]
                    frames[frame_index] = frames[frame_index][EOI + 2 :]
                    frame_to_send = FrameData(
                        data=jpg_data,
                        serial_number=self.serial_number,
                    )
                    self.out_queue.put(frame_to_send)

    def start(self):
        self.setup_board()
        self.uvc_reader_thread = threading.Thread(target=self._read_uvc_data)
        self.frame_processing_thread = threading.Thread(target=self._process_uvc_data)

        self.uvc_reader_thread.start()
        self.frame_processing_thread.start()

    def stop(self):
        self.uvc_reader_thread.join(timeout=2.0)
        self.frame_processing_thread.join(timeout=2.0)
        print("stopping")

        # to stop the stream
        self.device.set_interface_altsetting(2, alternate_setting=0)
        video_endpoint = self.device[0][(INTERFACE_TO_READ_FROM, 0)][0]
        video_endpoint.clear_halt()
        # we did ask nicely
        self.device.reset()

        for interface in self.grabbed_interfaces[::-1]:
            usb.util.release_interface(self.device, interface)
            self.device.attach_kernel_driver(interface)
        usb.util.dispose_resources(self.device)


def find_devices() -> dict[str, OpenIrisDeviceDTO]:
    devices = usb.core.find(find_all=True, idVendor=0x303A, idProduct=0x8000)
    found_devices = {}
    for device in devices:
        found_devices[device.serial_number] = OpenIrisDeviceDTO(
            serial_number=device.serial_number,
            device_handle=device,
        )

    return found_devices


def main():
    loopback_camera = open_loopback("/dev/video10")
    devices = find_devices()
    print(devices)

    device_managers: list[DeviceManager] = []
    out_queue = queue.Queue()
    cancellation_event = threading.Event()

    for serial_number, deviceDTO in devices.items():
        cv2.namedWindow(serial_number)

        device_managers.append(
            DeviceManager(
                serial_number=serial_number,
                device=deviceDTO.device_handle,
                out_queue=out_queue,
                cancellation_event=cancellation_event,
            )
        )

    for device_manager in device_managers:
        device_manager.start()

    while True:
        try:
            image = out_queue.get()
            np_byte_array = np.frombuffer(image.data, dtype=np.uint8)
            i = cv2.imdecode(np_byte_array, cv2.IMREAD_COLOR)
            cv2.imshow(image.serial_number, i)
            try:
                push_frame(loopback_camera, image.data)
            except Exception as e:
                print(e)

            if cv2.waitKey(1) & 0xFF == ord("q"):
                cancellation_event.set()
                for device_manager in device_managers:
                    device_manager.stop()
                break
        except Exception as e:
            print(f"Main loop exception: {e}")


if __name__ == "__main__":
    main()
