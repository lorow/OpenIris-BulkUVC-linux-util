POC WIP docs, do not rely on them as I am writing them as I go

The idea behind this project is to fix what's broken with v4l2 and have uvc bulk working again 

First. We'll need VID and PID, they hopefully stay the same but better safe than sorry + it's for me anyway.

Run `lsusb` to list every device there is. We're looking for ETVR Openiris. XXXX:YYYY correspond to its VID and PID.
In this case 

`303a:8000`

With this, run 

`lsusb -v -d 303a:8000` 

To grab the device info. 

One can also discover the device with 

```
dmesg -w
```

While plugging the board in.


To talk to it via code, however, we'll need something more - udev rules:

```
sudo vim /etc/udev/rules.d/99-openiris.rules
```

Add

```
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="303a", ATTR{idProduct}=="8000", MODE="0666"
```

and reload.

```
sudo udevadm control --reload-rules
sudo udevadm trigger
```


This will grant us access to the boards.

