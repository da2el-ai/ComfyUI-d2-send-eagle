import json
import os
import numpy as np
import json
import base64
from pathlib import Path
from typing import Dict, List, Optional, Literal

import yaml
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from datetime import datetime

import folder_paths

from .modules.util import util
from .modules.eagle_api import EagleAPI
from .modules.params_extractor import ParamsExtractor

from .my_types import TNodeParams, TGenInfo, D2_TD2Pipe

FORCE_WRITE_PROMPT = False

# eagle_server_url が "auto" のときに読む送信先の候補
SERVERS_FILE = Path(__file__).resolve().parent / "eagle_servers.yaml"

MIME_TYPES = {
    "webp": "image/webp",
    "jpeg": "image/jpeg",
    "png": "image/png",
}

LOG_PREFIX = "[D2 Send Eagle]"



class D2_SendEagle:
    def __init__(self):
        self.output_dir = folder_paths.get_output_directory()
        self.type = "output"
        self.output_folder = ""
        self.subfolder_name = ""
        self.eagle_api:EagleAPI = EagleAPI()


    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "format": (["webp", "png", "jpeg"],),
                # webpの時に可逆（lossless）不可逆（lossy）どちらにするか
                "lossless_webp": (
                    "BOOLEAN",
                    {"default": True, "label_on": "lossless", "label_off": "lossy"},
                ),
                # webp lossy または jpeg の時の圧縮率
                "compression": (
                    "INT",
                    {"default": 90, "min": 1, "max": 100, "step": 1},
                ),
                # プロンプトやモデルをEagleタグに保存するか
                "save_tags": ([
                    "None",
                    "Prompt + Checkpoint",
                    "Prompt",
                    "Checkpoint",
                ],),
                # 保存するファイル名
                "filename_template": (
                    "STRING",
                    {"multiline": False, "default":"{model}-{seed}"},
                ),
                # Eagleフォルダ
                "eagle_folder": (
                    "STRING",
                    {"default": ""}
                ),
                # プレビュー表示するか
                "preview": (
                    "BOOLEAN",
                    {"default": True, "label_on": "ON", "label_off": "OFF"},
                ),
            },
            "optional":{
                # ポジティブプロンプト
                "positive": (
                    "STRING",
                    {"forceInput": True, "multiline": True},
                ),
                # ネガティブプロンプト
                "negative": (
                    "STRING",
                    {"forceInput": True, "multiline": True},
                ),
                # その他メモ
                "memo_text": (
                    "STRING",
                    {"multiline": True},
                ),
                "d2_pipe": ("D2_TD2Pipe",),
                # Eagleの接続先
                # "auto" なら eagle_servers.yaml から自動判定(ファイルが無ければ localhost)
                "eagle_server_url": ("STRING", {"default": "auto"}),
                # eagle_server_url にURLを直接指定したときのポート
                "eagle_port": ("INT", {"default": 41595, "min": 1, "max": 65535}),
                # Eagle API トークン
                "eagle_token": ("STRING", {"default": ""}),
            },
            "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"},
        }

    RETURN_TYPES = ("STRING", "STRING", "IMAGE")
    RETURN_NAMES = ("positive", "negative", "IMAGE", )
    FUNCTION = "add_item"
    OUTPUT_NODE = True
    CATEGORY = "D2"

    # ######################
    # ノード実行で呼ばれる関数
    # Eagleに画像を送る
    def add_item(
        self,
        images,
        format = "webp",
        lossless_webp = False,
        save_tags = "None",
        filename_template = "{model}-{width}-{height}-{seed}",
        eagle_folder = "",
        compression = 80,
        positive = "",
        negative = "",
        preview = True,
        memo_text = "",
        eagle_server_url = "auto",
        eagle_port = 41595,
        eagle_token = "",
        d2_pipe: Optional[D2_TD2Pipe] = None,
        prompt: Optional[Dict] = None,
        extra_pnginfo: Optional[Dict] = None,
    ):
        # Eagleの送信先を決定(バッチごとに1回)
        send_to_eagle = self._resolve_eagle_target(eagle_server_url, eagle_port, eagle_token)

        self.output_folder, self.subfolder_name = self.get_output_folder()

        results = list()
        params = TNodeParams(
            format = format,
            lossless_webp = lossless_webp,
            save_tags = save_tags,
            filename_template = filename_template,
            eagle_folder = eagle_folder,
            compression = compression,
            positive = self.__class__.get_prompt_value("positive", positive, d2_pipe),
            negative = self.__class__.get_prompt_value("negative", negative, d2_pipe),
            memo_text = memo_text,
            prompt = prompt,
            extra_pnginfo = extra_pnginfo,
        )

        for image in images:
          results.append(self.create_image_object(image, params, d2_pipe, send_to_eagle))

        if(preview):
            return {
                "ui": {"images": results},
                "result": (params["positive"], params["negative"], images,)
            }

        return {
            "result": (params["positive"], params["negative"], images,)
        }

    # ######################
    # Eagleの送信先を決める
    # 送信先があれば True、なければ False(ローカル保存のみ)
    def _resolve_eagle_target(self, server_url:str, port:int, token:str) -> bool:
        url = (server_url or "").strip()

        # URLが指定されていればその値を使う
        if url and url.lower() != "auto":
            self.eagle_api.set_server_url(url, port, token)
            return True

        # eagle_servers.yaml が無い(または空)なら従来どおり localhost に送る
        servers = self._load_servers()
        if not servers:
            self.eagle_api.set_server_url("localhost", port, token)
            return True

        # 候補に問い合わせ、応答したEagleに送る
        alive = EagleAPI.detect_servers(servers)
        if not alive:
            print(f"{LOG_PREFIX} No running Eagle found in {SERVERS_FILE.name}. Images are saved locally only.")
            return False

        if len(alive) > 1:
            names = ", ".join(s["name"] for s in alive)
            print(f"{LOG_PREFIX} Multiple Eagle servers responded ({names}). Sending to the first one: {alive[0]['name']}")

        target = alive[0]
        self.eagle_api.set_server(target["url"], target["token"])
        print(f"{LOG_PREFIX} Sending to: {target['name']}")
        return True

    # ######################
    # eagle_servers.yaml から送信先の候補を読み込む
    @staticmethod
    def _load_servers() -> List[Dict]:
        if not SERVERS_FILE.exists():
            return []
        try:
            with open(SERVERS_FILE, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            servers = data.get("servers") or []
            return [s for s in servers if isinstance(s, dict) and s.get("url")]
        except (OSError, yaml.YAMLError, AttributeError) as e:
            print(f"{LOG_PREFIX} Failed to load {SERVERS_FILE.name}: {e}")
            return []

    @classmethod
    def get_prompt_value(cls, mode: Literal["positive","negative"], value: Optional[str], d2_pipe: Optional[D2_TD2Pipe]) -> str:
        if value:
            return value
        if d2_pipe is not None and getattr(d2_pipe, mode) is not None:
            return getattr(d2_pipe, mode)
        return ""

    # ######################
    # イメージオブジェクトを作成
    def create_image_object(self, image, params:TNodeParams, d2_pipe:D2_TD2Pipe | None, send_to_eagle:bool = True) -> dict:
        normalized_pixels = 255.0 * image.cpu().numpy()
        img = Image.fromarray(np.clip(normalized_pixels, 0, 255).astype(np.uint8))

        # 生成パラメータ整理
        paramsExtractor = self.create_generate_params(img, params, d2_pipe)
        # 必要な生成パラメーターをまとめたもの
        gen_info = paramsExtractor.gen_info
        # EagleやPNGInfo用に整形したもの
        formated_info = paramsExtractor.format_info(params["memo_text"])

        # print("generate_params", gen_info)
        # print("format_info", formated_info)

        # 画像をローカルに保存
        file_name, file_full_path = self.save_image(img, params, gen_info, formated_info)

        # Eagleに送信
        if send_to_eagle:
            self._send_to_eagle(file_name, file_full_path, params, gen_info, formated_info)

        return {
            "filename": file_name, "subfolder": self.subfolder_name, "type": self.type
        }

    # ######################
    # Eagleに画像を送信
    # 送信に失敗してもワークフローは止めない(画像はローカルに保存済み)
    def _send_to_eagle(self, file_name:str, file_full_path:str, params:TNodeParams, gen_info:TGenInfo, formated_info:str):
        try:
            # Eagleフォルダが指定されているならフォルダIDを取得
            folder_id = self.eagle_api.find_or_create_folder(params["eagle_folder"])

            # 別マシンのEagleでも受け取れるよう、保存済みファイルを Base64 の data URL で送る
            with open(file_full_path, "rb") as f:
                img_str = base64.b64encode(f.read()).decode("utf-8")
            mime_type = MIME_TYPES.get(params["format"], "image/png")

            # Eagleに送る情報を作成
            item = {
                "url": f"data:{mime_type};base64,{img_str}",
                "name": file_name,
                "annotation": formated_info,
                "tags": [],
            }

            # タグを取得
            item["tags"] = self.get_tags(params, gen_info)

            ret = self.eagle_api.add_item_from_url(data=item, folder_id=folder_id)
            if not isinstance(ret, dict) or ret.get("status") != "success":
                print(f"{LOG_PREFIX} Eagle did not accept the item: {file_name}")

        except Exception as e:
            print(f"{LOG_PREFIX} Failed to send to Eagle ({type(e).__name__}): {file_name}")
            print(f"{LOG_PREFIX} Saved locally at: {file_full_path}")

    # ######################
    # 登録タグを取得
    def get_tags(self, params:TNodeParams, gen_info:TGenInfo) -> list:
        if(params["save_tags"] == "Prompt + Checkpoint"):
          return [*util.get_prompt_tags(gen_info["positive"]), gen_info["model_name"]]

        elif(params["save_tags"] == "Prompt"):
          return util.get_prompt_tags(gen_info["positive"])

        elif(params["save_tags"] == "Checkpoint"):
          return [gen_info["model_name"]]

        return []


    # ######################
    # 画像をローカルに保存
    def save_image(self, img, params:TNodeParams, gen_info:TGenInfo, formated_info:str):
        file_name = ""
        file_full_path = ""

        if params["format"] == "webp":
            # Save webp image file
            file_name = self.get_filename(params["filename_template"], 'webp', gen_info)
            file_full_path = os.path.join(self.output_folder, file_name)

            exif = util.get_exif_from_prompt(img, formated_info, params["extra_pnginfo"], params["prompt"])

            img.save(
                file_full_path,
                quality = params["compression"],
                exif = exif,
                lossless = params["lossless_webp"],
            )

        elif params["format"] == "jpeg":
            # Save jpeg image file
            file_name = self.get_filename(params["filename_template"], 'jpeg', gen_info)
            file_full_path = os.path.join(self.output_folder, file_name)

            exif = util.get_exif_from_prompt(img, formated_info, params["extra_pnginfo"], params["prompt"])

            img.save(
                file_full_path,
                quality = params["compression"],
                optimize = True,
                exif = exif,
            )

        else:
            # Save png image file
            file_name = self.get_filename(params["filename_template"], 'png', gen_info)
            file_full_path = os.path.join(self.output_folder, file_name)

            metadata = PngInfo()

            if params["prompt"] is not None:
                metadata.add_text("prompt", json.dumps(params["prompt"]))
            if params["extra_pnginfo"] is not None:
                for x in params["extra_pnginfo"]:
                    metadata.add_text(x, json.dumps(params["extra_pnginfo"][x]))

            img.save(file_full_path, pnginfo=metadata, compress_level=4)

        return file_name, file_full_path


    # ######################
    # 画像保存パスを取得
    def get_output_folder(self):
        subfolder_name = datetime.now().strftime("%Y-%m-%d")

        # 画像保存用フォルダが無ければ作成
        output_folder = os.path.join(self.output_dir, subfolder_name)

        if not os.path.exists(output_folder):
            os.makedirs(output_folder)

        return output_folder, subfolder_name


    # ######################
    # 生成パラメーターを取得
    def create_generate_params(self, img, params:TNodeParams, d2_pipe:D2_TD2Pipe | None) -> ParamsExtractor:
        # print("[SendEagle] create_generate_params - ", params )
        paramsExtractor = ParamsExtractor(params)
        paramsExtractor.gen_info["width"] = img.width
        paramsExtractor.gen_info["height"] = img.height
        

        # pipe が指定されていればその値を入力する
        if d2_pipe != None:
            if d2_pipe.steps != None:
                paramsExtractor.gen_info["steps"] = d2_pipe.steps 
            if d2_pipe.sampler_name:
                paramsExtractor.gen_info["sampler_name"] = d2_pipe.sampler_name 
            if d2_pipe.scheduler:
                paramsExtractor.gen_info["scheduler"] = d2_pipe.scheduler 
            if d2_pipe.cfg != None:
                paramsExtractor.gen_info["cfg"] = d2_pipe.cfg 
            if d2_pipe.seed != None:
                paramsExtractor.gen_info["seed"] = d2_pipe.seed 
            if d2_pipe.ckpt_name:
                paramsExtractor.gen_info["model_name"] = d2_pipe.ckpt_name.replace("\\", "__")

        return paramsExtractor


    # ######################
    # ファイルネームを取得
    def get_filename(self, template:str, ext:str, gen_info:TGenInfo) -> str:
        base = template.format(
          width = gen_info["width"],
          height = gen_info["height"],
          model = gen_info["model_name"],
          steps = gen_info["steps"],
          seed = gen_info["seed"],
        )

        return f"{util.get_datetime_str_msec()}-{base}.{ext}"
