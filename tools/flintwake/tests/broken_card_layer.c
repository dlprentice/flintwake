// A Vulkan layer that pretends the graphics card has a fault. No card is harmed: the calls just don't reach the driver any more.
// Without CARD_IS_FULL the card is lost after 40 submissions. With it, the card has no room for new buffers while the value is
// "yes", none for the buffers that carry uploads while it is "uploads", and none for large ones while it is their size in bytes. SLOW_SHADERS makes every shader version take that
// many milliseconds longer to build, as on a player's first start, or none can be built if it is "fail".
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <vulkan/vk_layer.h>

static PFN_vkGetInstanceProcAddr next_instance_proc;
static PFN_vkGetDeviceProcAddr next_device_proc;
static PFN_vkQueueSubmit next_submit;
static PFN_vkCreateBuffer next_create_buffer;
static PFN_vkCreateGraphicsPipelines next_create_pipelines;
static int submissions;

// Every layer finds the next one in the creation info, and moves the list on for that one.
#define NEXT(m_info, m_type) \
	while (m_info && !(m_info->sType == m_type && m_info->function == VK_LAYER_LINK_INFO)) \
		m_info = (void *)m_info->pNext; \
	if (!m_info) \
		return VK_ERROR_INITIALIZATION_FAILED;

static VKAPI_ATTR VkResult VKAPI_CALL create_instance(const VkInstanceCreateInfo *p_info, const VkAllocationCallbacks *p_allocator, VkInstance *r_instance) {
	VkLayerInstanceCreateInfo *link = (void *)p_info->pNext;
	NEXT(link, VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO)
	next_instance_proc = link->u.pLayerInfo->pfnNextGetInstanceProcAddr;
	link->u.pLayerInfo = link->u.pLayerInfo->pNext;
	return ((PFN_vkCreateInstance)next_instance_proc(VK_NULL_HANDLE, "vkCreateInstance"))(p_info, p_allocator, r_instance);
}

static VKAPI_ATTR VkResult VKAPI_CALL create_device(VkPhysicalDevice p_card, const VkDeviceCreateInfo *p_info, const VkAllocationCallbacks *p_allocator, VkDevice *r_device) {
	VkLayerDeviceCreateInfo *link = (void *)p_info->pNext;
	NEXT(link, VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO)
	PFN_vkGetInstanceProcAddr instance_proc = link->u.pLayerInfo->pfnNextGetInstanceProcAddr;
	next_device_proc = link->u.pLayerInfo->pfnNextGetDeviceProcAddr;
	link->u.pLayerInfo = link->u.pLayerInfo->pNext;
	VkResult result = ((PFN_vkCreateDevice)instance_proc(VK_NULL_HANDLE, "vkCreateDevice"))(p_card, p_info, p_allocator, r_device);
	if (result == VK_SUCCESS) {
		next_submit = (PFN_vkQueueSubmit)next_device_proc(*r_device, "vkQueueSubmit");
		next_create_buffer = (PFN_vkCreateBuffer)next_device_proc(*r_device, "vkCreateBuffer");
		next_create_pipelines = (PFN_vkCreateGraphicsPipelines)next_device_proc(*r_device, "vkCreateGraphicsPipelines");
	}
	return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL queue_submit(VkQueue p_queue, uint32_t p_count, const VkSubmitInfo *p_submits, VkFence p_fence) {
	return !getenv("CARD_IS_FULL") && ++submissions > 40 ? VK_ERROR_DEVICE_LOST : next_submit(p_queue, p_count, p_submits, p_fence);
}

// The game itself sets the variable while it runs. Refusing only vkAllocateMemory isn't enough: the engine still has room in blocks that it got earlier.
static VKAPI_ATTR VkResult VKAPI_CALL create_buffer(VkDevice p_device, const VkBufferCreateInfo *p_info, const VkAllocationCallbacks *p_allocator, VkBuffer *r_buffer) {
	const char *full = getenv("CARD_IS_FULL");
	unsigned long large = full ? strtoul(full, NULL, 10) : 0;
	bool refused = full && (!strcmp(full, "yes") || (large && p_info->size >= large) || (!strcmp(full, "uploads") && p_info->usage == VK_BUFFER_USAGE_TRANSFER_SRC_BIT));
	return refused ? VK_ERROR_OUT_OF_DEVICE_MEMORY : next_create_buffer(p_device, p_info, p_allocator, r_buffer);
}

static VKAPI_ATTR VkResult VKAPI_CALL create_pipelines(VkDevice p_device, VkPipelineCache p_cache, uint32_t p_count, const VkGraphicsPipelineCreateInfo *p_infos, const VkAllocationCallbacks *p_allocator, VkPipeline *r_pipelines) {
	const char *slow = getenv("SLOW_SHADERS");
	if (slow && !strcmp(slow, "fail"))
		return VK_ERROR_OUT_OF_DEVICE_MEMORY;
	usleep(slow ? atoi(slow) * 1000 : 0);
	return next_create_pipelines(p_device, p_cache, p_count, p_infos, p_allocator, r_pipelines);
}

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetDeviceProcAddr(VkDevice p_device, const char *p_name) {
	if (!strcmp(p_name, "vkGetDeviceProcAddr"))
		return (PFN_vkVoidFunction)vkGetDeviceProcAddr;
	if (!strcmp(p_name, "vkQueueSubmit"))
		return (PFN_vkVoidFunction)queue_submit;
	if (!strcmp(p_name, "vkCreateBuffer"))
		return (PFN_vkVoidFunction)create_buffer;
	if (!strcmp(p_name, "vkCreateGraphicsPipelines"))
		return (PFN_vkVoidFunction)create_pipelines;
	return next_device_proc(p_device, p_name);
}

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetInstanceProcAddr(VkInstance p_instance, const char *p_name) {
	if (!strcmp(p_name, "vkGetInstanceProcAddr"))
		return (PFN_vkVoidFunction)vkGetInstanceProcAddr;
	if (!strcmp(p_name, "vkCreateInstance"))
		return (PFN_vkVoidFunction)create_instance;
	if (!strcmp(p_name, "vkCreateDevice"))
		return (PFN_vkVoidFunction)create_device;
	if (!strcmp(p_name, "vkGetDeviceProcAddr"))
		return (PFN_vkVoidFunction)vkGetDeviceProcAddr;
	if (!strcmp(p_name, "vkQueueSubmit"))
		return (PFN_vkVoidFunction)queue_submit;
	if (!strcmp(p_name, "vkCreateBuffer"))
		return (PFN_vkVoidFunction)create_buffer;
	if (!strcmp(p_name, "vkCreateGraphicsPipelines"))
		return (PFN_vkVoidFunction)create_pipelines;
	return p_instance ? next_instance_proc(p_instance, p_name) : NULL;
}
