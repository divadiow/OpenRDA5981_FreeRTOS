#include <stdio.h>
#include "rda5981.h"
#include "FreeRTOS.h"
#include "task.h"
#include "serial_api.h"
#include "rda59xx_lwip.h"
#include "maclib_task.h"
#include "rda59xx_lwip.h"
#include "dhcps.h"
#include "rda5981_sys_data.h"
#include "rda_sys_wrapper.h"
#include "rda_def.h"
#include "rda59xx_daemon.h"
#include "lwip/api.h"
#include "lwip/netifapi.h"
#include "lwip/sys.h"
#include "maclib_task.h"

uint8_t macaddr[6];

void obk_task(void* pvParameters)
{
    rda59xx_wifi_init();
    Main_Init();
    while(1)
    {
        vTaskDelay(pdMS_TO_TICKS(1000));
        Main_OnEverySecond();
    }
}

extern uint32_t __bss_start__[];
extern uint32_t __bss_end__[];
void entry_main(void)
{
	//memset((void*)__bss_start__, 0, (__bss_end__ - __bss_start__));
    //memset((void*)0x00180000, 0, (96*1024));
    rda_soc_init();
    vPortInitialiseBlocks();
    /* tcpip_init calls lwip_init, which owns sys_init. */
    xTaskCreate(
        obk_task,
        "OpenBeken",
        8 * 256,
        NULL,
        15,
        NULL);
    NVIC_SetPriorityGrouping(0);
    rda5981_flash_read_mac_addr((unsigned char*)&macaddr);
    vTaskStartScheduler();
	while(1);
}
void vAssertCalled(const char* pcFile, unsigned long ulLine)
{
    printf("Assert failed in %s at line %lu\n", pcFile, ulLine);
    taskDISABLE_INTERRUPTS(); // or taskENTER_CRITICAL();
    for(;; ); // Halt the system for a debugger
}
void vApplicationStackOverflowHook(TaskHandle_t xTask, char* pcTaskName)
{
    printf("Stack overflow: %s\n", pcTaskName);
    while(1);
}
void vApplicationMallocFailedHook(void)
{
    printf("vApplicationMallocFailedHook\n");
}