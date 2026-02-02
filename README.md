# Eufy RoboVac Integration for Home Assistant

A Home Assistant custom integration for Eufy RoboVac devices using local Tuya protocol.

## Supported Models

This integration supports various Eufy RoboVac models including:
- RoboVac L60 (T2267) - with protobuf command support
- RoboVac L60 Hybrid (T2268)
- RoboVac G30 series
- RoboVac X8 series
- And many more (see `robovac.py` for full list)

## Features

- **Local Control**: Uses local Tuya protocol - no cloud dependency
- **Basic Controls**: Start, Stop, Pause, Return to Base, Locate
- **Fan Speed Control**: Quiet, Standard, Turbo, Max
- **Status Monitoring**: Battery level, cleaning state, error codes
- **L60 Support**: Protobuf-encoded commands for newer models

## Installation

### HACS (Recommended)

1. Add this repository as a custom repository in HACS
2. Search for "Eufy RoboVac" and install
3. Restart Home Assistant
4. Add the integration via Settings > Integrations

### Manual Installation

1. Copy the `custom_components/robovac` folder to your Home Assistant config directory
2. Restart Home Assistant
3. Add the integration via Settings > Integrations

## Configuration

The integration uses config flow. You'll need:
- Eufy account email and password
- The vacuum will be auto-discovered on your local network

## Usage

### Services

- `vacuum.start` - Start cleaning
- `vacuum.stop` - Stop cleaning
- `vacuum.pause` - Pause cleaning
- `vacuum.return_to_base` - Return to charging dock
- `vacuum.locate` - Make the vacuum beep
- `vacuum.set_fan_speed` - Set suction power
- `vacuum.send_command` - Send custom commands

### Custom Commands

```yaml
service: vacuum.send_command
target:
  entity_id: vacuum.your_robovac
data:
  command: roomClean
  params:
    roomIds: [1, 2]
    count: 1
```

Available commands:
- `edgeClean` - Edge cleaning mode
- `smallRoomClean` - Small room mode
- `autoClean` - Auto cleaning mode
- `roomClean` - Clean specific rooms (requires room IDs)
- `autoReturn` - Toggle auto return
- `doNotDisturb` - Toggle do not disturb
- `boostIQ` - Toggle Boost IQ

## Credits

Based on [codefoodpixels/robovac](https://github.com/codefoodpixels/robovac) with additional support for L60 series using protobuf commands.

## License

Apache License 2.0
