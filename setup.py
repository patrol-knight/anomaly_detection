import os
from glob import glob

from setuptools import find_packages, setup

package_name = 'lying_down_detection'

setup(
    name=package_name,
    version='0.0.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages',
            ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        (os.path.join('share', package_name, 'config'), glob('config/*.yaml')),
        (os.path.join('share', package_name, 'launch'), glob('launch/*.launch.py')),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='smores',
    maintainer_email='kko@knightscope.com',
    description='ROS 2 node for flagging lying-down people from skeleton detections.',
    license='MIT',
    extras_require={
        'test': [
            'pytest',
        ],
    },
    entry_points={
        'console_scripts': [
            'lying_down_node = lying_down_detection.lying_down_node:main',
        ],
    },
)
