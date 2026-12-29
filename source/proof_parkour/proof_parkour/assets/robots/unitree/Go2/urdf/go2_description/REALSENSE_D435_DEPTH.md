# Go2 RealSense D435 / D435i 深度相机配置

## 仿真推荐

Go2 跑酷策略可以直接用 **48×27 raycast** 近似真机 **480×270 原始深度图缩小 10 倍**后的几何采样。保持整幅图的视场和光学位姿时，每帧从 129,600 根射线降到 1,296 根。每个仿真像素取一根中心射线。真机缩放可能聚合多个像素，因此障碍边缘、细小物体和无效深度处容易出现差异。需要对照这些细节时，可用 480×270 仿真帧走与真机相同的预处理。

| 参数 | 推荐起点 |
| --- | --- |
| 真机输入 | 480×270，原始深度 `Z16`，30 fps |
| 仿真射线网格 | 48×27，`PinholeCameraPatternCfg` |
| 标称视场 | 水平 87°，垂直 58° |
| 48×27 标称内参（像素） | `fx=25.291, fy=24.355, cx=24.0, cy=13.5` |
| 深度定义 | `distance_to_image_plane`，沿光轴的 Z 深度，单位 m |
| PROOF 仿真采样周期 | `update_period=0.05`，即 20 Hz |
| PROOF 深度预处理范围 | 0.1–2.0 m，归一化到 0–1 |
| 优化版 URDF 光学原点相对 `base` 的位置（m） | `(0.334274, 0.017500, 0.088809)` |
| 优化版 URDF 的 raycast 朝向 | `convention="world"`，四元数 XYZW `(0, 0.258819, 0, 0.965926)`，光轴朝前下方 30° |

标称内参由视场换算，`fx = W / (2 tan(HFOV / 2))`，`fy = H / (2 tan(VFOV / 2))`，主点暂取图像中心。480×270 下对应 `(fx, fy, cx, cy) = (252.907, 243.546, 240.0, 135.0)`。部署时可换成真机内参换算后的值。[RealSense 视场规格](https://www.realsenseai.com/compare-depth-cameras/) · [Go2 优化版 URDF](urdf/go2_description_with_camera_30_bottom_collision_optimized.urdf)

当前 PROOF 训练先生成 48×27 深度，再裁去上下左右各 2 px，得到 **44×23** 的策略图像。真机走同一条管线时，可以先把整幅 480×270 缩到 48×27，再执行低分辨率裁剪，并匹配无效值处理、深度裁剪和归一化。上表位姿来自优化版 URDF，训练文件有自己的相机偏移配置。[PROOF 训练配置](../../../../../../tasks/locomotion/parkour/config/vanilla_vision_parkour_env_cfg.py)

将下例的 `pattern_cfg` 传给现有的 `NoisyRayCasterCameraCfg`。

```python
from isaaclab.sensors.ray_caster.patterns import PinholeCameraPatternCfg

pattern_cfg = PinholeCameraPatternCfg.from_intrinsic_matrix(
    intrinsic_matrix=[
        25.2907, 0.0, 24.0,
        0.0, 24.3546, 13.5,
        0.0, 0.0, 1.0,
    ],
    width=48,
    height=27,
    focal_length=1.0,
)
```

需要用渲染相机核对 480×270 图像时，在 `CameraCfg` 设置宽高和 `data_types=["distance_to_image_plane"]`。将该分辨率的内参填入 `PinholeCameraCfg` 的 `OpenCvPinholeDistortionCfg`，并设 `image_size=(480, 270)`。对理想针孔深度可用 `apply_lens_distortion=False`。

## 读真机指定分辨率的内参

在连接 D435 / D435i 的机器上运行以下命令。找 `Depth`、`Z16`、`480×270` 对应的内参项。要查其他分辨率，找同一深度流下对应的宽高。记录 `fx`、`fy`、`ppx`、`ppy`，以及畸变模型和系数。[RealSense 设备枚举工具](https://github.com/realsenseai/librealsense/blob/master/tools/enumerate-devices/readme.md)

```bash
rs-enumerate-devices -c
```

也可以用 `pyrealsense2` 打开指定的原始深度流，再从实际启用的 profile 读取标定。查询其他模式时修改 `width`、`height` 和 `fps`，组合以设备枚举结果为准。若流程已经做过 RGB 对齐，应使用对齐后帧的 profile 和目标相机坐标系。[RealSense SDK 投影与内参](https://dev.realsenseai.com/docs/projection-in-realsense-sdk-2-0/)

```python
import pyrealsense2 as rs

width, height, fps = 480, 270, 30
pipeline = rs.pipeline()
config = rs.config()
config.enable_stream(rs.stream.depth, width, height, rs.format.z16, fps)
active = pipeline.start(config)
try:
    depth = active.get_stream(rs.stream.depth).as_video_stream_profile()
    intr = depth.get_intrinsics()
    print(f"{intr.width}x{intr.height} @ {depth.fps()} fps")
    print(f"fx={intr.fx}, fy={intr.fy}, ppx={intr.ppx}, ppy={intr.ppy}")
    print(f"model={intr.model}, coeffs={intr.coeffs}")
finally:
    pipeline.stop()
```

## 将真机内参换算到 48×27

对整幅图按像素中心映射缩放时，用下式计算传给 `PinholeCameraPatternCfg.from_intrinsic_matrix()` 的内参。RealSense 把左上像素中心记为 `(0, 0)`，IsaacLab 的 raycast 在 `(u + 0.5, v + 0.5)` 发射射线，因此主点要先加半个像素，再随分辨率缩放。[RealSense 像素坐标约定](https://dev.realsenseai.com/docs/projection-in-realsense-sdk-2-0/#pixel-coordinates)

```python
sx, sy = 48 / intr.width, 27 / intr.height  # 480×270 时均为 0.1
fx = sx * intr.fx
fy = sy * intr.fy
cx = sx * (intr.ppx + 0.5)
cy = sy * (intr.ppy + 0.5)
intrinsic_matrix = [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0]
```

配合现有训练时，把上面的 `intrinsic_matrix` 用在 **48×27 裁剪前**的射线网格。若需要单独使用裁剪后 44×23 图像的内参，焦距保持原值，主点的横纵坐标各减 2。若在真机图像上先裁剪再缩放，按实际顺序先减去左、上裁剪量，再按裁剪后的宽高计算缩放比例。

上述换算只描述射线方向。若真机使用 librealsense 的 decimation filter，以输出帧的实际尺寸和内参为准。该滤波器支持 2–8 倍线性缩小，并可能对输出尺寸补齐，480×270 到 48×27 的 10 倍缩小需要应用层预处理。[RealSense 后处理滤波器](https://dev.realsenseai.com/docs/post-processing-filters/#decimation-filter)
