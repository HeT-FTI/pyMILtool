"""
FMU 适配器模块：封装基于 fmpy 的 FMI 2.0 Co-Simulation 模型加载与交互
"""
import os
import shutil
from typing import Dict, List, Union, Optional
import fmpy
from fmpy.fmi2 import FMU2Slave


class FMUAdapter:
    """
    FMI 2.0 Co-Simulation FMU 适配器
    负责 FMU 实例创建、变量绑定、输入写入、单步推进、输出读取及生命周期管理
    """

    def __init__(self, fmu_path: str, instance_name: Optional[str] = None):
        """
        初始化 FMU 适配器
        :param fmu_path: .fmu 文件的绝对路径或相对路径
        :param instance_name: 实例名称，若为空则默认使用文件名
        """
        self.fmu_path = os.path.abspath(fmu_path)
        if not os.path.exists(self.fmu_path):
            raise FileNotFoundError(f"未找到 FMU 文件: {self.fmu_path}")

        self.instance_name = instance_name or os.path.splitext(os.path.basename(self.fmu_path))[0]
        self.unzip_dir = None
        self.model_description = None
        self.fmu_slave: Optional[FMU2Slave] = None
        self.is_initialized = False

        # 变量名到 ValueReference 及类型的映射
        self.var_name_to_vr: Dict[str, int] = {}
        self.var_name_to_type: Dict[str, str] = {}
        self.var_name_to_causality: Dict[str, str] = {}

        self._load_metadata()

    def _load_metadata(self):
        """解压 FMU 并解析 modelDescription.xml 元数据"""
        self.unzip_dir = fmpy.extract(self.fmu_path)
        self.model_description = fmpy.read_model_description(self.unzip_dir)

        for var in self.model_description.modelVariables:
            self.var_name_to_vr[var.name] = var.valueReference
            self.var_name_to_type[var.name] = var.type
            self.var_name_to_causality[var.name] = var.causality

    def initialize(self, start_time: float = 0.0, stop_time: Optional[float] = None,
                   tolerance: Optional[float] = None,
                   initial_values: Optional[Dict[str, float]] = None):
        """
        实例化 FMU 并完成初始化握手
        :param start_time: 仿真起始时间 (s)
        :param stop_time: 仿真终止时间 (s)
        :param tolerance: 相对求解容差，None 表示沿用 FMU 默认
        :param initial_values: 需在初始化前写入的初值 (如 Twat_init_C)。
                               FMI 2.0 中只有在 enterInitializationMode() 之前写入的值
                               才会被模型当作初始状态，初始化模式内写入会被忽略。
        """
        if self.fmu_slave is not None:
            self.terminate()

        model_identifier = self.model_description.coSimulation.modelIdentifier
        guid = self.model_description.guid

        self.fmu_slave = FMU2Slave(
            guid=guid,
            unzipDirectory=self.unzip_dir,
            modelIdentifier=model_identifier,
            instanceName=self.instance_name
        )

        # 实例化
        self.fmu_slave.instantiate()

        # 实验设置
        self.fmu_slave.setupExperiment(
            startTime=start_time,
            stopTime=stop_time,
            tolerance=tolerance
        )

        # 初始化前写入初值，使模型以这些值作为初始状态
        if initial_values:
            self._write_real(initial_values)

        # 进入与退出初始化模式
        self.fmu_slave.enterInitializationMode()
        self.fmu_slave.exitInitializationMode()
        self.is_initialized = True

    def _write_real(self, values: Dict[str, float]):
        """写入实数变量（不做初始化状态检查，供初始化阶段与 set_real 共用）"""
        vrs = []
        vals = []
        for name, val in values.items():
            if name not in self.var_name_to_vr:
                raise KeyError(f"变量 '{name}' 不存在于模型 [{self.instance_name}] 中")
            vrs.append(self.var_name_to_vr[name])
            vals.append(float(val))

        if vrs:
            self.fmu_slave.setReal(vrs, vals)

    def set_real(self, values: Dict[str, float]):
        """
        设置连续实数输入变量
        :param values: 字典格式 {变量名: 浮点数值}
        """
        if not self.is_initialized:
            raise RuntimeError(f"FMU 实例 [{self.instance_name}] 尚未初始化，无法写入变量")

        self._write_real(values)

    def get_real(self, names: Union[str, List[str]]) -> Union[float, Dict[str, float]]:
        """
        读取实数输出或内部变量
        :param names: 单个变量名字符串或变量名列表
        :return: 若输入单变量名则返回单个 float，若为列表则返回字典 {变量名: float}
        """
        if not self.is_initialized:
            raise RuntimeError(f"FMU 实例 [{self.instance_name}] 尚未初始化，无法读取变量")

        is_single = isinstance(names, str)
        query_list = [names] if is_single else names

        vrs = []
        for name in query_list:
            if name not in self.var_name_to_vr:
                raise KeyError(f"变量 '{name}' 不存在于模型 [{self.instance_name}] 中")
            vrs.append(self.var_name_to_vr[name])

        raw_vals = self.fmu_slave.getReal(vrs)
        result_dict = {name: val for name, val in zip(query_list, raw_vals)}

        return result_dict[names] if is_single else result_dict

    def do_step(self, current_time: float, step_size: float) -> bool:
        """
        单步积分推进
        :param current_time: 当前通信点时间 (s)
        :param step_size: 通信步长 (s)
        :return: 步进是否成功

        注：fmpy 的 FMU2Slave.doStep() 不返回状态码（返回 None），
        只有部分版本会返回整数状态。因此 None 视为成功，整数则按 fmi2OK == 0 判断。
        """
        if not self.is_initialized:
            raise RuntimeError(f"FMU 实例 [{self.instance_name}] 尚未初始化，无法单步仿真")

        status = self.fmu_slave.doStep(
            currentCommunicationPoint=current_time,
            communicationStepSize=step_size
        )
        return True if status is None else status == 0

    def terminate(self):
        """终止仿真并释放 FMU 实例资源"""
        if self.fmu_slave is not None:
            try:
                self.fmu_slave.terminate()
            except Exception:
                pass
            try:
                self.fmu_slave.freeInstance()
            except Exception:
                pass
            self.fmu_slave = None

        self.is_initialized = False

    def cleanup(self):
        """释放资源并清除磁盘临时解压目录"""
        self.terminate()
        if self.unzip_dir and os.path.exists(self.unzip_dir):
            try:
                shutil.rmtree(self.unzip_dir, ignore_errors=True)
            except Exception:
                pass
            self.unzip_dir = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup()

    def get_variable_summary(self) -> Dict[str, Dict]:
        """获取所有输入输出变量信息字典"""
        summary = {}
        for var in self.model_description.modelVariables:
            summary[var.name] = {
                "causality": var.causality,
                "type": var.type,
                "vr": var.valueReference,
                "start": var.start,
                "unit": var.unit
            }
        return summary
