import json
import ssl
from datetime import datetime,timedelta

from paho.mqtt import client as mqtt_client
from ImageHandler import ImageHandler
import numpy as np


class Eink_Panel:

    def __init__(self,configfile,mqtt_settings = "config/mqtt_config1.cfg"):
        self.configfile = configfile
        self.config = json.load(open(configfile))
        mqtt_data = json.load(open(mqtt_settings))
        self.height = 480
        self.counter = 0
        self.width = 800
        self.quarter_pixels = int(self.height*self.width/4/2)
        self.ocatal_pixels = int(self.quarter_pixels)
        self.state = "no Connection"
        self.last_update = None
        self.next_image_name = None
        self.img_handler = ImageHandler()
        self.ack_topic = "Eink_frame/"+self.config["name"]+"/ack"
        self.reset_topic = "Eink_frame/"+self.config["name"]+"/reset"
        self.request_image = "Eink_frame/"+self.config["name"]+"/get_image"
        self.send_topic = "Eink_frame/"+self.config["name"]+"/send_image"
        self.client = mqtt_client.Client("Eink_Panel_Handler_"+self.config["name"])
        self.image = self.load_next_image()
        self.client.on_connect = self.on_connect
        self.client.username_pw_set(mqtt_data["user"], mqtt_data["password"])
        if mqtt_data.get("tls", True):
            ca_certs = mqtt_data.get("ca_certs")
            if ca_certs:
                self.client.tls_set(ca_certs=ca_certs, tls_version=ssl.PROTOCOL_TLSv1_2)
            else:
                self.client.tls_set(tls_version=ssl.PROTOCOL_TLSv1_2)
        self.client.connect(mqtt_data["broker"], mqtt_data["port"])
        self.client.loop_forever()


    def __del__(self):
        self.client.loop_stop()

    def on_connect(self,client, userdata, flags, rc):
        self.client.subscribe(self.ack_topic)
        self.client.subscribe(self.reset_topic)
        self.client.subscribe(self.request_image)
        self.client.on_message = self.callback

    def callback(self,client,userdata,msg):
        if(msg.topic == self.reset_topic):
            self.reset()
        elif msg.topic == self.request_image:
            self.img_request()
        elif msg.topic == self.ack_topic:
            self.send_image(msg.payload.decode())

    def reset(self):
        self.state = "WAIT"
        self.last_update = None

    def _send_section(self, part_num):
        self.state = f"SENT SECTION {part_num}"
        start = (part_num - 1) * self.ocatal_pixels
        end = part_num * self.ocatal_pixels
        data = {"part": part_num, "img": self.image[start:end]}
        self.client.publish(self.send_topic, json.dumps(data), qos=1)

    def img_request(self):
        if self.state == "no Connection":
            self.state = "WAIT"
        if self.state == "WAIT":
            # you can delete the True if you want to have errors when the client trys to update
            if self.last_update is None or datetime.now() - self.last_update > timedelta(minutes=self.config["refresh"]) or True:
                self._send_section(1)
            else:
                data = {"error": "Too early request"}
                self.client.publish(self.send_topic, json.dumps(data))
        else:
            # handling the error that the panel connection did break - and allows for a fresh restart.
            self._send_section(1)

    def send_image(self, part):
        if self.state.startswith("SENT SECTION "):
            try:
                current_part = int(self.state.split()[-1])
            except ValueError:
                return
            if part == str(current_part):
                if 1 <= current_part < 8:
                    self._send_section(current_part + 1)
                elif current_part == 8:
                    self.state = "Update Status Infos"
                    data = {
                        "part": 9,
                        "refresh": self.config["refresh"],
                        "image_name": self.next_image_name,
                    }
                    self.client.publish(self.send_topic, json.dumps(data), qos=1)
        elif self.state == "Update Status Infos" and part == "9":
            with open(self.configfile) as fp:
                self.config = json.load(fp)
            self.config["current_image"] = self.next_image_name
            with open(self.configfile, "wt") as fp:
                json.dump(self.config, fp)
            self.image = self.load_next_image()
            self.last_update = datetime.now()
            self.state = "WAIT"

    def load_next_image(self):
        if self.config["current_image"] == "no data - waiting for panel connection":
            self.next_image_name = self.config["images"][0]
        else :
            try:
                self.next_image_name = self.config["images"][(self.config["images"].index(self.config["current_image"])+1)%len(self.config["images"])]
            except:
                self.next_image_name = self.config["images"][0]
        return self.serialize(self.img_handler.get_image_array(self.next_image_name))

    def serialize(self, img):
        if isinstance(img, np.ndarray):
            arr = img if img.dtype == np.uint8 else img.astype(np.uint8)
        else:
            arr = np.asarray(list(img), dtype=np.uint8)
        return arr.tobytes().hex().upper()



if __name__ == "__main__":
    panel = Eink_Panel("eink_panel_storage/eink1.json")