use nusb::descriptors::ConfigurationDescriptor;
use nusb::transfer::{Bulk, ControlIn, ControlOut, ControlType, In, Recipient, TransferError};
use nusb::{DeviceInfo, list_devices};
use std::collections::HashMap;
use std::time::Duration;
use thiserror::Error;
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

const ETVR_MANUFACTURER_STRING: &str = "ETVR";
const SET_CUR: u8 = 0x01;
const GET_CUR: u8 = 0x81;

const VIDEO_CLASS_INTERFACE_NUMBER: u8 = 14;
const VIDEO_CLASS_BULK_OUT_SUBCLASS: u8 = 2;

const PROBE_CONTROL: u16 = 0x01 << 8;
const PROBE_COMMIT_CONTROL: u16 = 0x02 << 8;

const VS_INTERFACE: u16 = 3;
const VS_PACKET_SIZE: u16 = 34;

const READING_BUFFERS_LIMIT: usize = 8;

#[derive(Error, Debug)]
pub enum DeviceSetupError {
    #[error("Failed to open device: {0}")]
    OpenDevice(#[from] nusb::Error),
    #[error("Failed to get active configuration: {0}")]
    ActiveConfiguration(#[from] nusb::ActiveConfigurationError),
    #[error("Failed to perform handshake: {0}")]
    HandshakeError(#[from] TransferError),
}

struct Frame {
    serial_number: String,
    data: Vec<u8>,
}

struct Device {
    pub serial_number: String,
    pub device_handle: DeviceInfo,
    pub claimed_interfaces: Vec<nusb::Interface>,
    frame_channel: Option<mpsc::Sender<Frame>>,
    temp_frame_storage: HashMap<u8, Vec<u8>>,
}

impl Device {
    pub fn new(serial_number: String, device_handle: DeviceInfo) -> Self {
        Self {
            serial_number,
            device_handle,
            claimed_interfaces: Vec::new(),
            frame_channel: None,
            temp_frame_storage: HashMap::new(),
        }
    }

    pub fn with_frame_channel(mut self, frame_channel: mpsc::Sender<Frame>) -> Self {
        self.frame_channel = Some(frame_channel);
        self
    }

    async fn open_device_fd(&self) -> Result<nusb::Device, nusb::Error> {
        self.device_handle.open().await
    }

    async fn claim_interfaces(
        &mut self,
        active_configuration: &ConfigurationDescriptor<'_>,
        dev: &nusb::Device,
    ) {
        for interface in active_configuration.interfaces() {
            println!(
                "interface: {} - {:#?}",
                interface.interface_number(),
                interface.first_alt_setting()
            );
            // we only need to claim interfaces of the Video class
            if interface.first_alt_setting().class() == VIDEO_CLASS_INTERFACE_NUMBER {
                let interface_number = interface.interface_number();
                println!(
                    "[SETUP] - [{}] Trying to claim interface {}",
                    &self.serial_number, interface_number
                );

                match dev.detach_and_claim_interface(interface_number).await {
                    Ok(claimed_interface) => {
                        println!(
                            "[SETUP] - [{}] Interface {} claimed",
                            &self.serial_number, interface_number
                        );
                        self.claimed_interfaces.push(claimed_interface);
                    }
                    Err(err) => {
                        println!(
                            "[SETUP] Failed to detach and claim interface {}: {} for device: {}",
                            interface_number, err, &self.serial_number
                        );
                    }
                }
            }
        }
    }

    async fn perform_handshake(&self, device: &nusb::Device) -> Result<(), TransferError> {
        println!(
            "[HANDSHAKE] - [{}] Performing first step - GET_CUR",
            self.serial_number
        );
        let result = device
            .control_in(
                ControlIn {
                    control_type: ControlType::Class,
                    recipient: Recipient::Interface,
                    request: GET_CUR,
                    value: PROBE_CONTROL,
                    index: VS_INTERFACE,
                    length: VS_PACKET_SIZE,
                },
                Duration::from_secs(1),
            )
            .await?;

        println!(
            "[HANDSHAKE] - [{}] First step result: {:?}",
            self.serial_number, result
        );
        println!(
            "[HANDSHAKE] - [{}] Performing second step - SET_CUR",
            self.serial_number
        );

        device
            .control_out(
                ControlOut {
                    control_type: ControlType::Class,
                    recipient: Recipient::Interface,
                    request: SET_CUR,
                    value: PROBE_CONTROL,
                    index: VS_INTERFACE,
                    data: &result,
                },
                Duration::from_secs(1),
            )
            .await?;
        println!("[HANDSHAKE] - [{}] Second step done", self.serial_number);

        println!(
            "[HANDSHAKE] - [{}] Performing third step - SET_CUR Commit",
            self.serial_number
        );
        device
            .control_out(
                ControlOut {
                    control_type: ControlType::Class,
                    recipient: Recipient::Interface,
                    request: SET_CUR,
                    value: PROBE_COMMIT_CONTROL,
                    index: VS_INTERFACE,
                    data: &result,
                },
                Duration::from_secs(1),
            )
            .await?;
        println!("[HANDSHAKE] - [{}] Third step done", self.serial_number);

        Ok(())
    }

    pub async fn setup(&mut self) -> Result<(), DeviceSetupError> {
        let device_fd = self.open_device_fd().await?;

        let active_configuration = device_fd.active_configuration()?;
        println!("Using active configuration: {:#?}", active_configuration);
        self.claim_interfaces(&active_configuration, &device_fd)
            .await;

        self.perform_handshake(&device_fd).await?;
        Ok(())
    }

    pub async fn cleanup(&self) {
        let device_fd = match self.open_device_fd().await {
            Ok(device_fd) => device_fd,
            Err(e) => {
                eprintln!("Failed to open device fd: {}", e);
                return;
            }
        };

        println!("Claimed interfaces {}", &self.claimed_interfaces.len());
        for claimed_interface in self.claimed_interfaces.iter() {
            let claimed_interface_number = claimed_interface.interface_number();
            println!(
                "[CLEANUP] - [{}] Attaching [{}] back to the kernel driver",
                &self.serial_number, claimed_interface_number
            );
            match claimed_interface.endpoint::<Bulk, In>(0x83) {
                Ok(mut endpoint) => {
                    println!("Clearing halt");
                    let _ = endpoint
                        .clear_halt()
                        .await
                        .map_err(|e| eprintln!("Clear halt failed {}", e));
                }
                Err(_) => {
                    // if the endpoint does not exist, we have nothing to clear
                    println!("No interface to clear, skipping");
                }
            }
            let _ = device_fd
                .attach_kernel_driver(claimed_interface_number)
                .map_err(|e| {
                    println!(
                        "Failed to attach kernel driver: {} for device: {}",
                        e, self.serial_number
                    );
                });
        }

        // hack, since clear halt doesn't really work, we additionally restart the device
        println!(
            "[CLEANUP] - [{}] - Workaround, resetting device",
            self.serial_number
        );
        let _ = device_fd
            .reset()
            .await
            .map_err(|e| eprintln!("Failed to restart device with error: {}", e));
    }

    pub async fn run(&mut self, cancellation_token: CancellationToken) {
        // all of this can be a separate function, I think
        let reader_interface = self.claimed_interfaces.iter().find(|interface| {
            let interface_descriptor = interface.descriptor().unwrap();
            interface_descriptor.class() == VIDEO_CLASS_INTERFACE_NUMBER
                && interface_descriptor.subclass() == VIDEO_CLASS_BULK_OUT_SUBCLASS
        });
        if reader_interface.is_none() {
            println!("[RUN] [{}] -  No interface found", self.serial_number);
            return;
        }
        let reader_interface = reader_interface.unwrap();
        let interface_descriptor = reader_interface.descriptor().unwrap();
        let reader_endpoint_descriptor = interface_descriptor.endpoints().next();

        if reader_endpoint_descriptor.is_none() {
            println!("[RUN] [{}] -  No endpoint found", self.serial_number);
            return;
        }
        let reader_endpoint_descriptor = reader_endpoint_descriptor.unwrap();
        let mut reader_endpoint = reader_interface
            .endpoint::<Bulk, In>(reader_endpoint_descriptor.address())
            .unwrap();

        while reader_endpoint.pending() < READING_BUFFERS_LIMIT {
            let buffer = reader_endpoint.allocate(reader_endpoint.max_packet_size());
            reader_endpoint.submit(buffer);
        }

        loop {
            tokio::select! {
                _ = cancellation_token.cancelled() => {return},
                completion = reader_endpoint.next_complete() => {
                    if let Err(e) = completion.status {eprintln!("Transfer failed: {}", e);}
                    self.process_usb_data(&completion).await;
                    reader_endpoint.submit(completion.buffer);
                }
            }
        }
    }

    async fn process_usb_data(&mut self, usb_data: &nusb::transfer::Completion) {
        if usb_data.buffer.is_empty() {
            println!("[RUN] No USB data available");
            return;
        }

        let first_bytes = &usb_data.buffer[0..2];
        // 0 => Frame A
        // 1 => Frame B

        // there's a bug where we only get one frame and nothing else then, find out why
        match first_bytes {
            [2, 1] => {
                self.temp_frame_storage
                    .entry(0)
                    .or_default()
                    .extend_from_slice(&usb_data.buffer[2..]);
            }
            [2, 3] => {
                println!("[RUN] A END detected");
                self.temp_frame_storage
                    .entry(0)
                    .or_default()
                    .extend_from_slice(&usb_data.buffer[2..]);

                // we should be fine to panic here, after all if we don't have a channel
                // we can't send anything
                let send_result = self
                    .frame_channel
                    .as_ref()
                    .unwrap()
                    .send(Frame {
                        serial_number: self.serial_number.clone(),
                        data: self.temp_frame_storage.entry(0).or_default().clone(),
                    })
                    .await;

                match send_result {
                    Ok(_) => {}
                    Err(err) => {
                        println!("Send B result: {}", err);
                    }
                }

                self.temp_frame_storage.entry(0).insert_entry(Vec::new());
            }
            [2, 0] => {
                self.temp_frame_storage
                    .entry(1)
                    .or_default()
                    .extend_from_slice(&usb_data.buffer[2..]);
            }
            [2, 2] => {
                println!("[RUN] B END detected");
                self.temp_frame_storage
                    .entry(1)
                    .or_default()
                    .extend_from_slice(&usb_data.buffer[2..]);

                // we should be fine to panic here, after all if we don't have a channel
                // we can't send anything
                let send_result = self
                    .frame_channel
                    .as_ref()
                    .unwrap()
                    .send(Frame {
                        serial_number: self.serial_number.clone(),
                        data: self.temp_frame_storage.entry(1).or_default().clone(),
                    })
                    .await;

                match send_result {
                    Ok(_) => {}
                    Err(err) => {
                        println!("Send B result: {}", err);
                    }
                }

                self.temp_frame_storage.entry(1).insert_entry(Vec::new());
            }
            _ => {
                eprintln!("[RUN] Unknown frame type: {:?}", first_bytes);
            }
        };
    }
}

async fn discover_devices() -> tokio::io::Result<Vec<Device>> {
    Ok(list_devices()
        .await?
        .filter(|dev| dev.manufacturer_string().unwrap_or("") == ETVR_MANUFACTURER_STRING)
        .map(|dev| Device::new(dev.serial_number().unwrap().to_string(), dev))
        .collect::<Vec<_>>())
}

async fn run_device(
    device: Device,
    frame_channel: mpsc::Sender<Frame>,
    cancellation_token: CancellationToken,
) {
    let mut device = device.with_frame_channel(frame_channel);

    if let Err(e) = device.setup().await {
        eprintln!(
            "Failed to setup device: {} with error - {}",
            device.serial_number, e
        );
        return;
    }

    loop {
        // since device.run loops infinitely, we will only copy the token once
        let cancellation_token_clone = cancellation_token.clone();
        tokio::select! {
        _ = cancellation_token.cancelled() => {
            println!("[RUN_DEVICE] - [{}] Device completed, cleaning up", &device.serial_number);
            device.cleanup().await;
            break;
        }
        _ = device.run(cancellation_token_clone) => {}
        }
    }
}

async fn submit_to_v4l2(
    mut frame_channel: mpsc::Receiver<Frame>,
    cancellation_token: CancellationToken,
) {
    loop {
        tokio::select! {
            _ = cancellation_token.cancelled() => {return},
            data = frame_channel.recv() => {
                if let Some(frame) = data {
                    println!("Got data for {} with {:?}",frame.serial_number, frame.data)
                }
            }
        }
    }
}

#[tokio::main]
async fn main() -> tokio::io::Result<()> {
    let devices = discover_devices().await?;
    let cancellation_token = CancellationToken::new();
    let (tx, rx) = mpsc::channel::<Frame>(30);
    let mut join_set = tokio::task::JoinSet::new();

    println!("Found {} devices", devices.len());
    for device in devices {
        let channel = tx.clone();
        let cancellation_token_clone = cancellation_token.clone();
        println!("Spawning device handler");
        join_set.spawn(run_device(device, channel, cancellation_token_clone));
    }
    println!("Spawning Submit to V4L2 task");
    join_set.spawn(submit_to_v4l2(rx, cancellation_token.clone()));
    println!("Spawning cancellation handler");
    join_set.spawn(async move {
        tokio::signal::ctrl_c().await.unwrap();
        cancellation_token.cancel();
        println!("Ctrl-C received, shutting down");
    });

    join_set.join_all().await;
    Ok(())
}
