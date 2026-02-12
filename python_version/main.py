import pprint

import usb.core
import usb.util

INTERFACES_TO_GRAB = ["Video"]
GRABBED_INTERFACES = []

INTERFACE_TO_READ_FROM = 3  # todo make detection of it by endpoints

CONTROL_INTERFACE = 0xA1

# as defined in the 1.1 UVC spec
SET_CUR = 0x01
GET_CUR = 0x81

PROBE_CONTROL = 0x01 << 8
PROBE_COMMIT_CONTROL = 0x02 << 8
VS_INTERFACE = 3
VS_PACKET_SIZE = 34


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


# Idea:
# Spin two threads + main
# One thread solly for decoding and displaying the frame
# Second thread for getting the data out of the device and sending the frame to the first thread once we reach the end
# main thread to monitor user input
# I did have one thing like that with UDP streamer


def main():
    dev = usb.core.find(idVendor=0x303A, idProduct=0x8000)
    if dev is None:
        raise ValueError("Device not found")

    device_state = get_device_state(dev)
    print(
        f"Initial device state: \n CDC: {device_state[0]}, \n CDC Data: {device_state[1]}, \n video0: {device_state[2]}, \n video1: {device_state[3]} \n"
    )

    for dev_config in dev:
        for interface in dev_config:
            interface_name = str(interface)
            if any(
                [
                    desired_interface in interface_name
                    for desired_interface in INTERFACES_TO_GRAB
                ]
            ) and dev.is_kernel_driver_active(interface.bInterfaceNumber):
                print(f"Grabbing {interface.bInterfaceNumber}")
                dev.detach_kernel_driver(interface.bInterfaceNumber)
                usb.util.claim_interface(dev, interface.bInterfaceNumber)
                GRABBED_INTERFACES.append(interface.bInterfaceNumber)

    device_state = get_device_state(dev)
    print(
        f"Device state after grabbing: \n CDC: {device_state[0]}, \n CDC Data: {device_state[1]}, \n video0: {device_state[2]}, \n video1: {device_state[3]} \n"
    )

    resp = dev.get_active_configuration()
    print("=" * 10)
    print(resp)
    print("=" * 10)

    # get ctrl transfer 0xA1, get_cur, probe control, vs interface, packet size
    # bmRequestType: 0xA1 (Device-to-Host, Class, Interface)
    print("First handshake")
    response = dev.ctrl_transfer(
        CONTROL_INTERFACE, GET_CUR, PROBE_CONTROL, VS_INTERFACE, VS_PACKET_SIZE
    )
    print("First handshake done, we got: ", response.tobytes().hex())

    # 2. SET_CUR Probe: Send it back to 'negotiate'
    # bmRequestType: 0x21 (Host-to-Device, Class, Interface)
    second_response = dev.ctrl_transfer(
        0x21, SET_CUR, PROBE_CONTROL, VS_INTERFACE, response
    )
    print("Second handshake done, we got: ", second_response)

    # 3. SET_CUR Commit: Tell the device to start its things
    dev.ctrl_transfer(0x21, SET_CUR, PROBE_COMMIT_CONTROL, VS_INTERFACE, response)
    print("Stream Committed.")

    uvc_data = []
    tries = 500
    video_endpoint = dev[0][(3, 0)][0]
    for attempt in range(tries):
        try:
            data = dev.read(video_endpoint.bEndpointAddress, 4096)
            pprint.pprint(data)
            uvc_data.append(data)
        except Exception as e:
            print(e)
            continue

    print("Since we're done, let's return the control to the kernel \n")

    for interface in GRABBED_INTERFACES[::-1]:
        usb.util.release_interface(dev, interface)
        dev.attach_kernel_driver(interface)

    device_state = get_device_state(dev)
    print(
        f"Device state after returning control: \n CDC: {device_state[0]}, \n CDC Data: {device_state[1]}, \n video0: {device_state[2]}, \n video1: {device_state[3]} \n"
    )

    usb.util.dispose_resources(dev)


if __name__ == "__main__":
    main()
