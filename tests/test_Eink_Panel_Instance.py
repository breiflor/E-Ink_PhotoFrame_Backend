import json
import numpy as np
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Mock ImageHandler and mqtt_client before importing Eink_Panel
import sys
sys.modules['ImageHandler'] = MagicMock()

import paho.mqtt.client as mqtt_client
mock_mqtt = MagicMock()
mqtt_client.Client = MagicMock(return_value=mock_mqtt)

from Eink_Panel_Instance import Eink_Panel

@pytest.fixture
def temp_env(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    # Create MQTT config
    mqtt_config = config_dir / "mqtt_config1.cfg"
    mqtt_data = {
        "user": "test_user",
        "password": "test_password",
        "broker": "localhost",
        "port": 1883
    }
    with open(mqtt_config, "w") as f:
        json.dump(mqtt_data, f)

    # Create Panel config
    panel_config = tmp_path / "panel1.json"
    panel_data = {
        "name": "panel1",
        "refresh": 60,
        "current_image": "no data - waiting for panel connection",
        "images": ["img1", "img2"]
    }
    with open(panel_config, "w") as f:
        json.dump(panel_data, f)

    return panel_config, mqtt_config

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_init(mock_load_image, temp_env):
    mock_load_image.return_value = "mocked_image_data"
    panel_config, mqtt_config = temp_env

    # Make loop_forever non-blocking by mocking it
    mock_mqtt.loop_forever = MagicMock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))

    assert panel.config["name"] == "panel1"
    assert panel.state == "no Connection"
    assert panel.image == "mocked_image_data"

    # Check MQTT setup
    mock_mqtt.username_pw_set.assert_called_with("test_user", "test_password")
    mock_mqtt.connect.assert_called_with("localhost", 1883)
    mock_mqtt.loop_forever.assert_called_once()

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_on_connect(mock_load_image, temp_env):
    mock_load_image.return_value = "mocked_image_data"
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))

    panel.on_connect(mock_mqtt, None, None, 0)

    mock_mqtt.subscribe.assert_any_call("Eink_frame/panel1/ack")
    mock_mqtt.subscribe.assert_any_call("Eink_frame/panel1/reset")
    mock_mqtt.subscribe.assert_any_call("Eink_frame/panel1/get_image")
    assert mock_mqtt.on_message == panel.callback

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_callback_reset(mock_load_image, temp_env):
    mock_load_image.return_value = "mocked_image_data"
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))

    msg = MagicMock()
    msg.topic = "Eink_frame/panel1/reset"

    panel.callback(mock_mqtt, None, msg)

    assert panel.state == "WAIT"
    assert panel.last_update is None

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_img_request(mock_load_image, temp_env):
    full_image = bytes(i % 251 for i in range(192000)).hex().upper()
    mock_load_image.return_value = full_image
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()
    mock_mqtt.publish.reset_mock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))
    panel.state = "WAIT"
    panel.last_update = None

    panel.img_request()

    assert panel.state == "SENT SECTION 1"
    mock_mqtt.publish.assert_called_once()
    topic, payload = mock_mqtt.publish.call_args.args
    assert topic == "Eink_frame/panel1/send_image"
    assert mock_mqtt.publish.call_args.kwargs.get("qos") == 1
    assert payload.startswith('{"part": 1, "img": "')
    parsed = json.loads(payload)
    assert parsed["part"] == 1
    assert len(parsed["img"]) == 48000
    assert parsed["img"] == full_image[:48000]

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_send_image_sequence(mock_load_image, temp_env):
    full_image = bytes(i % 251 for i in range(192000)).hex().upper()
    assert len(full_image) == 384000
    mock_load_image.return_value = full_image
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()
    mock_mqtt.publish.reset_mock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))
    panel.next_image_name = "img1"

    # Trigger part 1 via img_request
    panel.img_request()
    assert panel.state == "SENT SECTION 1"

    # Acknowledge parts 1..7 to trigger sections 2..8
    for part_num in range(1, 8):
        panel.send_image(str(part_num))
        assert panel.state == f"SENT SECTION {part_num + 1}"

    # Acknowledge part 8 to trigger part 9 (status/refresh metadata)
    panel.send_image("8")
    assert panel.state == "Update Status Infos"

    # Verify all 8 image chunks + part 9 metadata message
    assert len(mock_mqtt.publish.call_args_list) == 9
    received_chunks = []
    for part_num, call in enumerate(mock_mqtt.publish.call_args_list[:8], start=1):
        topic, payload = call.args
        assert topic == "Eink_frame/panel1/send_image"
        assert call.kwargs.get("qos") == 1
        assert payload.startswith(f'{{"part": {part_num}, "img": "')
        parsed = json.loads(payload)
        assert parsed["part"] == part_num
        assert len(parsed["img"]) == 48000
        received_chunks.append(parsed["img"])

    reconstructed = "".join(received_chunks)
    assert len(reconstructed) == 384000
    assert reconstructed == full_image

    # Verify part 9 payload
    part9_call = mock_mqtt.publish.call_args_list[8]
    assert part9_call.args[0] == "Eink_frame/panel1/send_image"
    assert part9_call.kwargs.get("qos") == 1
    part9_payload = json.loads(part9_call.args[1])
    assert part9_payload == {"part": 9, "refresh": 60, "image_name": "img1"}

    # Acknowledge part 9 to complete transfer and update config
    panel.send_image("9")
    assert panel.state == "WAIT"
    assert panel.last_update is not None

    # Verify config was updated
    with open(panel_config, "r") as f:
        data = json.load(f)
        assert data["current_image"] == "img1"

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_serialize(mock_load_image, temp_env):
    mock_load_image.return_value = ""
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()

    panel = Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))

    arr_1d = np.array([0x00, 0x0F, 0x14, 0xFF], dtype=np.uint8)
    assert panel.serialize(arr_1d) == "000F14FF"

    arr_2d = np.array([[0x10, 0x35], [0x62, 0x04]], dtype=np.uint8)
    assert panel.serialize(arr_2d) == "10356204"

    assert panel.serialize([0x01, 0xAB, 0xCD]) == "01ABCD"

@patch('Eink_Panel_Instance.Eink_Panel.load_next_image')
def test_tls_config_options(mock_load_image, temp_env):
    import ssl
    mock_load_image.return_value = ""
    panel_config, mqtt_config = temp_env
    mock_mqtt.loop_forever = MagicMock()

    # 1. Default (no "tls" key) -> TLS enabled with system CA
    mock_mqtt.tls_set.reset_mock()
    Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))
    mock_mqtt.tls_set.assert_called_once_with(tls_version=ssl.PROTOCOL_TLSv1_2)

    # 2. Explicit "tls": false (internal Docker bridge) -> tls_set not called
    mock_mqtt.tls_set.reset_mock()
    with open(mqtt_config, "w") as f:
        json.dump({
            "user": "test_user",
            "password": "test_password",
            "broker": "mosquitto",
            "port": 1883,
            "tls": False,
        }, f)
    Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))
    mock_mqtt.tls_set.assert_not_called()

    # 3. Custom ca_certs -> tls_set called with ca_certs
    mock_mqtt.tls_set.reset_mock()
    with open(mqtt_config, "w") as f:
        json.dump({
            "user": "test_user",
            "password": "test_password",
            "broker": "bsave.synology.me",
            "port": 8883,
            "tls": True,
            "ca_certs": "/app/certs/ca.crt",
        }, f)
    Eink_Panel(configfile=str(panel_config), mqtt_settings=str(mqtt_config))
    mock_mqtt.tls_set.assert_called_once_with(
        ca_certs="/app/certs/ca.crt",
        tls_version=ssl.PROTOCOL_TLSv1_2,
    )

