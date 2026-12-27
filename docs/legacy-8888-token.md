# Device token setup for TCP 8888 appliances

Some Samsung appliances from about 2018 to 2022 expose an older local HTTPS interface on TCP port 8888 instead of OCF over CoAP/DTLS. Alongside a client certificate, this interface requires a **device token**.

## How token requests work

1. Add the appliance by IP address in LocalThings. Setup detects the TCP 8888 interface and asks for a **device token**.
2. Leave the **Device token** field empty and submit. Home Assistant listens on TCP port 8889 and asks the appliance on port 8888 to issue a token, waiting up to a minute and a half (90 seconds).
3. While Home Assistant waits, switch on Remote Control, Smart Control or Smart Connect, whichever your model has, as its manual describes. Some models need it on before you submit, or need it switched off and on again: check the notes for your model below.
4. Make sure the appliance can reach Home Assistant on port 8889. If it cannot, obtain a token another way and paste it into the field instead.
5. If the appliance later rejects its stored token, Home Assistant prompts for a new one through reauthentication using the same flow.

Some appliances refuse Home Assistant's self-signed callback certificate on port 8889. When that happens, setup prompts for an `AC14K_M` CA certificate and key, then runs the token request again.

## Hardware-confirmed owner observations

Check the notes for your model before starting. Owners reported these steps on their own appliances.

- **WW6500 washers and the Samsung FlexDry dryer:** Close the door and switch Remote Control (Smart Control) on at the appliance before requesting a token. On these models, leaving Remote Control off can cause the appliance to leave Wi-Fi shortly after going idle.
- **NZ36K7570R and NZ30K7570RS cooktops, NV51K777OS Flex Duo wall oven, and NQ70M6650DS microwave/oven combo:** **If Smart Connect is already on, no token will be returned.** Turn Smart Connect off, submit the empty token request in LocalThings, then turn Smart Connect on while Home Assistant waits.
- **RF28K9380SR refrigerator:** When setup asks for the token, hold **Lighting / Control Lock** for about 5 seconds, until `"on"` shows in the freezer temperature display. It refuses the automatic certificate, so setup then asks for an `AC14K_M` CA certificate and key, and needs both to finish.
- **WW9000HE washer and a sibling washer reporting `LCD_Washer_14K`:** **Won't return a token while they can reach Samsung's servers.** Block the washer's internet access at your router while keeping it on your local network, then turn Smart Control off and on at the washer and request the token.
- **DW60M9970SS dishwasher:** The dishwasher returned a token only after its owner blocked internet access while keeping it on the local network, then switched Smart Control off and back on while Home Assistant waited. It refused the automatic certificate, so setup asked for the `AC14K_M` CA certificate and key.
- **RF28HMELBSR refrigerator:** Block outbound internet access while keeping it on the local network, submit the empty token request in LocalThings, then on the door touchscreen open **Settings → Device Authentification → Authentificate**. It refuses the automatic certificate, so setup asks for an `AC14K_M` CA certificate and key and needs both to finish.
- **POWERbot SR20K9350WK and VR20K9350WK robot vacuums (`powerbot_9040_16K` or `powerbot_9300_16K`):** While Home Assistant waits, hold **Recharge** (the button with the docking station symbol) on the robot's infrared remote for more than 3 seconds. The robot's display scrolls **ALLOWED** when it accepts. The remote's Smart Control button didn't produce a token. Two owners of a `powerbot_9300_16K` were then asked for the `AC14K_M` CA certificate and key.
